
import json
from decimal import Decimal

import httpx
from fastapi import HTTPException

from app.core.config import settings


def get_monnify_base_url() -> str:
    return settings.monnify_base_url.rstrip("/")


def get_monnify_headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }


def parse_monnify_response(response: httpx.Response, operation: str) -> dict:
    try:
        data = response.json()
    except ValueError:
        raise HTTPException(
            status_code=502,
            detail=f"Monnify returned an invalid {operation} response.",
        )

    if not data.get("requestSuccessful"):
        raise HTTPException(
            status_code=502,
            detail={
                "message": f"Monnify could not complete the {operation}.",
                "provider_code": data.get("responseCode"),
                "provider_message": data.get("responseMessage"),
            },
        )

    response_body = data.get("responseBody")

    if not isinstance(response_body, dict):
        raise HTTPException(
            status_code=502,
            detail=f"Monnify returned an incomplete {operation} response.",
        )

    return response_body


async def get_monnify_access_token() -> str:
    if not all([
        settings.monnify_api_key,
        settings.monnify_secret_key,
        settings.monnify_contract_code,
    ]):
        raise HTTPException(
            status_code=503,
            detail="Monnify credentials are not configured.",
        )

    url = f"{get_monnify_base_url()}/api/v1/auth/login"

    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await client.post(
                url,
                auth=httpx.BasicAuth(
                    settings.monnify_api_key,
                    settings.monnify_secret_key,
                ),
            )

        response.raise_for_status()
        data = response.json()

        if not data.get("requestSuccessful"):
            raise HTTPException(
                status_code=502,
                detail="Monnify authentication was unsuccessful.",
            )

        token = data.get("responseBody", {}).get("accessToken")

        if not token:
            raise HTTPException(
                status_code=502,
                detail="Monnify did not return an access token.",
            )

        return token

    except httpx.HTTPStatusError as exc:
        raise HTTPException(
            status_code=502,
            detail=(
                "Monnify rejected authentication "
                f"(HTTP {exc.response.status_code})."
            ),
        )

    except httpx.RequestError:
        raise HTTPException(
            status_code=502,
            detail="Could not connect to Monnify.",
        )

    except ValueError:
        raise HTTPException(
            status_code=502,
            detail="Monnify returned an invalid authentication response.",
        )


async def create_reserved_account(
    *,
    account_reference: str,
    customer_name: str,
    customer_email: str,
    bvn: str | None = None,
    nin: str | None = None,
) -> dict:

    if not bvn and not nin:
        raise HTTPException(
            status_code=400,
            detail="A BVN or NIN is required.",
        )

    token = await get_monnify_access_token()

    payload = {
        "accountReference": account_reference,
        "accountName": customer_name,
        "currencyCode": "NGN",
        "contractCode": settings.monnify_contract_code,
        "customerEmail": customer_email,
        "customerName": customer_name,
        "getAllAvailableBanks": True,
    }

    if bvn:
        payload["bvn"] = bvn

    if nin:
        payload["nin"] = nin

    url = f"{get_monnify_base_url()}/api/v2/bank-transfer/reserved-accounts"

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                url,
                json=payload,
                headers=get_monnify_headers(token),
            )

        response.raise_for_status()

        return parse_monnify_response(
            response,
            "virtual-account creation",
        )

    except httpx.HTTPStatusError as exc:
        try:
            error_data = exc.response.json()
            provider_message = error_data.get(
                "responseMessage",
                "No validation message supplied.",
            )
            provider_code = error_data.get("responseCode")
        except ValueError:
            provider_message = "Monnify returned an unreadable error."
            provider_code = None

        raise HTTPException(
            status_code=502,
            detail={
                "message": "Monnify rejected the virtual-account request.",
                "provider_http_status": exc.response.status_code,
                "provider_code": provider_code,
                "provider_message": provider_message,
            },
        )

    except httpx.RequestError:
        raise HTTPException(
            status_code=502,
            detail="Could not connect to Monnify.",
        )


async def validate_bank_account(
    *,
    account_number: str,
    bank_code: str,
    bank_name: str | None = None,
) -> dict:
    """Verify a Nigerian bank account using Monnify Name Enquiry."""

    if not account_number or not bank_code:
        raise HTTPException(
            status_code=400,
            detail="Account number and bank code are required.",
        )

    token = await get_monnify_access_token()

    url = (
        f"{get_monnify_base_url()}"
        "/api/v2/disbursements/account/validate"
    )

    params = {
        "accountNumber": account_number,
        "bankCode": bank_code,
    }

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(
                url,
                params=params,
                headers=get_monnify_headers(token),
            )

        response.raise_for_status()

        account_data = parse_monnify_response(
            response,
            "bank account verification",
        )

        verified_name = account_data.get("accountName")
        verified_number = account_data.get("accountNumber")
        verified_bank_code = account_data.get("bankCode")
        verified_bank_name = account_data.get("bankName") or bank_name

        if not verified_name or not verified_number:
            raise HTTPException(
                status_code=502,
                detail=(
                    "Monnify did not return the verified "
                    "account name and account number."
                ),
            )

        if str(verified_number) != account_number:
            raise HTTPException(
                status_code=502,
                detail="Monnify returned an account number that does not match.",
            )

        if (
            verified_bank_code is not None
            and str(verified_bank_code) != bank_code
        ):
            raise HTTPException(
                status_code=502,
                detail="Monnify returned a bank code that does not match.",
            )

        return {
            "account_number": str(verified_number),
            "account_name": str(verified_name),
            "bank_code": (
                str(verified_bank_code)
                if verified_bank_code is not None
                else bank_code
            ),
            "bank_name": verified_bank_name,
        }

    except httpx.HTTPStatusError as exc:
        try:
            error_data = exc.response.json()
            provider_message = error_data.get(
                "responseMessage",
                "No validation message supplied.",
            )
            provider_code = error_data.get("responseCode")
        except ValueError:
            provider_message = "Monnify returned an unreadable error."
            provider_code = None

        raise HTTPException(
            status_code=502,
            detail={
                "message": "Monnify rejected the bank verification request.",
                "provider_http_status": exc.response.status_code,
                "provider_code": provider_code,
                "provider_message": provider_message,
            },
        )

    except httpx.RequestError:
        raise HTTPException(
            status_code=502,
            detail="Could not connect to Monnify for bank verification.",
        )


async def initiate_bank_transfer(
    *,
    amount_kobo: int,
    reference: str,
    narration: str,
    destination_bank_code: str,
    destination_account_number: str,
    destination_account_name: str,
    source_account_number: str,
) -> dict:
    """
    Initiate a single Monnify bank transfer.

    Amount is supplied in integer kobo and serialized as an
    exact two-decimal NGN JSON number.

    A PENDING_AUTHORIZATION response is not a completed transfer.
    """

    if isinstance(amount_kobo, bool) or not isinstance(amount_kobo, int):
        raise HTTPException(
            status_code=400,
            detail="Transfer amount must be an integer in kobo.",
        )

    if amount_kobo <= 0:
        raise HTTPException(
            status_code=400,
            detail="Transfer amount must be greater than zero.",
        )

    if not all([
        reference,
        narration,
        destination_bank_code,
        destination_account_number,
        destination_account_name,
        source_account_number,
    ]):
        raise HTTPException(
            status_code=400,
            detail="All transfer details are required.",
        )

    if len(reference) > 100:
        raise HTTPException(
            status_code=400,
            detail="Transfer reference is too long.",
        )

    token = await get_monnify_access_token()

    amount_naira = Decimal(amount_kobo) / Decimal("100")

    payload = {
        "amount": "__EXACT_AMOUNT__",
        "reference": reference,
        "narration": narration,
        "destinationBankCode": destination_bank_code,
        "destinationAccountNumber": destination_account_number,
        "destinationAccountName": destination_account_name,
        "currency": "NGN",
        "sourceAccountNumber": source_account_number,
    }

    payload_json = json.dumps(payload).replace(
        '"__EXACT_AMOUNT__"',
        format(amount_naira, ".2f"),
    )

    url = f"{get_monnify_base_url()}/api/v2/disbursements/single"

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                url,
                content=payload_json,
                headers=get_monnify_headers(token),
            )

        response.raise_for_status()

        return parse_monnify_response(
            response,
            "transfer initiation",
        )

    except httpx.HTTPStatusError as exc:
        try:
            error_data = exc.response.json()
            provider_message = error_data.get(
                "responseMessage",
                "No validation message supplied.",
            )
            provider_code = error_data.get("responseCode")
        except ValueError:
            provider_message = "Monnify returned an unreadable error."
            provider_code = None

        raise HTTPException(
            status_code=502,
            detail={
                "message": "Monnify rejected the transfer request.",
                "provider_http_status": exc.response.status_code,
                "provider_code": provider_code,
                "provider_message": provider_message,
            },
        )

    except httpx.RequestError:
        raise HTTPException(
            status_code=502,
            detail="Could not connect to Monnify to initiate the transfer.",
        )


async def authorize_bank_transfer(
    *,
    reference: str,
    authorization_code: str,
) -> dict:
    """Submit the OTP sent by Monnify to authorize a pending transfer."""

    if not reference or not authorization_code:
        raise HTTPException(
            status_code=400,
            detail="Transfer reference and authorization code are required.",
        )

    token = await get_monnify_access_token()

    url = (
        f"{get_monnify_base_url()}"
        "/api/v2/disbursements/single/validate-otp"
    )

    payload = {
        "reference": reference,
        "authorizationCode": authorization_code,
    }

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                url,
                json=payload,
                headers=get_monnify_headers(token),
            )

        response.raise_for_status()

        return parse_monnify_response(
            response,
            "transfer authorization",
        )

    except httpx.HTTPStatusError as exc:
        try:
            error_data = exc.response.json()
            provider_message = error_data.get(
                "responseMessage",
                "No validation message supplied.",
            )
            provider_code = error_data.get("responseCode")
        except ValueError:
            provider_message = "Monnify returned an unreadable error."
            provider_code = None

        raise HTTPException(
            status_code=502,
            detail={
                "message": "Monnify rejected the transfer authorization.",
                "provider_http_status": exc.response.status_code,
                "provider_code": provider_code,
                "provider_message": provider_message,
            },
        )

    except httpx.RequestError:
        raise HTTPException(
            status_code=502,
            detail="Could not connect to Monnify to authorize the transfer.",
        )


async def resend_bank_transfer_otp(*, reference: str) -> dict:
    """Ask Monnify to resend the authorization OTP."""

    if not reference:
        raise HTTPException(
            status_code=400,
            detail="Transfer reference is required.",
        )

    token = await get_monnify_access_token()

    url = (
        f"{get_monnify_base_url()}"
        "/api/v2/disbursements/single/resend-otp"
    )

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                url,
                json={"reference": reference},
                headers=get_monnify_headers(token),
            )

        response.raise_for_status()

        return parse_monnify_response(response, "OTP resend")

    except httpx.HTTPStatusError as exc:
        try:
            error_data = exc.response.json()
            provider_message = error_data.get(
                "responseMessage",
                "No validation message supplied.",
            )
            provider_code = error_data.get("responseCode")
        except ValueError:
            provider_message = "Monnify returned an unreadable error."
            provider_code = None

        raise HTTPException(
            status_code=502,
            detail={
                "message": "Monnify could not resend the transfer OTP.",
                "provider_http_status": exc.response.status_code,
                "provider_code": provider_code,
                "provider_message": provider_message,
            },
        )

    except httpx.RequestError:
        raise HTTPException(
            status_code=502,
            detail="Could not connect to Monnify to resend the OTP.",
        )


async def get_bank_transfer_status(*, reference: str) -> dict:
    """Retrieve the current status of a Monnify single transfer."""

    if not reference:
        raise HTTPException(
            status_code=400,
            detail="Transfer reference is required.",
        )

    token = await get_monnify_access_token()

    url = (
        f"{get_monnify_base_url()}"
        "/api/v2/disbursements/single/summary"
    )

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(
                url,
                params={"reference": reference},
                headers=get_monnify_headers(token),
            )

        response.raise_for_status()

        return parse_monnify_response(
            response,
            "transfer status lookup",
        )

    except httpx.HTTPStatusError as exc:
        try:
            error_data = exc.response.json()
            provider_message = error_data.get(
                "responseMessage",
                "No status message supplied.",
            )
            provider_code = error_data.get("responseCode")
        except ValueError:
            provider_message = "Monnify returned an unreadable error."
            provider_code = None

        raise HTTPException(
            status_code=502,
            detail={
                "message": "Monnify could not retrieve the transfer status.",
                "provider_http_status": exc.response.status_code,
                "provider_code": provider_code,
                "provider_message": provider_message,
            },
        )

    except httpx.RequestError:
        raise HTTPException(
            status_code=502,
            detail="Could not connect to Monnify to retrieve transfer status.",
        )
