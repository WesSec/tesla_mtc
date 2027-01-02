# MTC.py
"""
Client for interacting with the MultiTankcard (MTC) system.

This module provides the MTCClient class, which handles authentication,
session management, fetching transaction history, and submitting
reimbursement claims to the MTC platform. It is designed to be used
by applications that automate interactions with MTC, such as for
submitting EV charging session reimbursements.

The client manages cookies, CSRF tokens, and API versioning by
fetching necessary information from MTC's web resources.
"""

import os
import requests
import time
import logging
import re
from typing import Callable, Dict, Tuple, Any, Optional
from urllib.parse import unquote
from dotenv import load_dotenv
from datetime import datetime, timedelta, timezone
from requests.adapters import HTTPAdapter
from urllib3.exceptions import NewConnectionError
from util import Colors, HTTP_TIMEOUT, live_mode

# Module-level logger
# It's good practice to get the logger by the module's name.
# Applications using this module can then configure this logger.
logger = logging.getLogger(__name__)

# API version patterns for different endpoints.
# These patterns are used to extract dynamic API version strings from MTC's JavaScript files.
# Each key is an internal identifier for an endpoint, and the value is a tuple containing:
# 1. The regex pattern to find the API version.
# 2. The name of the JavaScript file where this pattern is expected.
API_PATTERNS: Dict[str, Tuple[str, str]] = {
    "appstoreurls": (
        'GetAppStoreUrls", "screenservices/OnTheMoveMultiTankcard_CW/ActionGetAppStoreUrls", "([^"]+)"',
        "OnTheMoveMultiTankcard_CW.controller.js",
    ),
    "login": (
        'AppLogin", "screenservices/OtmAcc_Account/ActionAppLogin", "([^"]+)"',
        "OtmAcc_Account.controller.js",
    ),
    "submit": (
        'Claim_Create", "screenservices/OtmTrx_Transactions/Claim/ClaimForm/ActionClaim_Create", "([^"]+)"',
        "OtmTrx_Transactions.Claim.ClaimForm.mvc.js",
    ),
}

# MTC's screen that lists the transactions. MTC renamed it from Overview on 2026-12-30. When it
# is renamed again, MTCClient looks the new name up in MTC's own list of scripts.
TRANSACTIONS_SCREEN: str = "Overview_NEW"
TRANSACTIONS_SCRIPT_PATTERN: str = r"/MultiTankcard/scripts/OtmTrx_Transactions\.Screen\.(\w+)\.mvc\.js"

# Initial CSRF token used for pre-login requests.
# This value was observed during the initial handshake with the MTC system
# and is required for the first few calls before a dynamic token is issued post-login.
INITIAL_CSRF_TOKEN: str = "T6C+9iB49TLra4jEsMeSckDMNhQ="

# MTC's daily claim limit can move a claim a few days before its charging session,
# so the duplicate check always looks back at least this far before the session.
CLAIM_DATE_MARGIN_DAYS: int = 7

DEFAULT_MAX_RECORDS: int = 400

# MTC's server (mtc.outsystemsenterprise.com) presents MTC's own *.mtc.nl certificate, which
# fails the normal host name check. Instead of switching verification off, the certificate
# chain is still verified against the trusted CAs, and the certificate must be valid for this name.
MTC_CERTIFICATE_NAME: str = "mtc.nl"


class MTCError(Exception):
    """MTC answered with an error."""


def _never_sent(error: Exception) -> bool:
    """Whether a request certainly did not reach MTC, because no connection was made."""
    if isinstance(error, requests.exceptions.ConnectTimeout):
        return True
    cause = error.args[0] if error.args else None
    return (isinstance(error, requests.exceptions.ConnectionError)
            and isinstance(getattr(cause, "reason", None), NewConnectionError))


class MTCAdapter(HTTPAdapter):
    """Transport for all MTC calls: verifies MTC's certificate for `certificate_name`
    (None: the normal check against the host name) and applies HTTP_TIMEOUT by default."""

    def __init__(self, certificate_name: Optional[str] = MTC_CERTIFICATE_NAME) -> None:
        self.certificate_name = certificate_name
        super().__init__()

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        if self.certificate_name:
            kwargs["assert_hostname"] = self.certificate_name
        super().init_poolmanager(*args, **kwargs)

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = HTTP_TIMEOUT
        return super().send(request, **kwargs)


def _oldest_transaction_date(transactions: list) -> Optional[datetime]:
    """Returns the oldest `DateTransaction` in the list, or None if none can be read."""
    dates = []
    for trx in transactions:
        try:
            parsed = datetime.fromisoformat(str(trx.get("DateTransaction")).replace("Z", "+00:00"))
        except ValueError:
            continue
        dates.append(parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc))
    return min(dates) if dates else None


class MTCClient:
    """
    A client for interacting with the MultiTankcard (MTC) web application.

    Manages session authentication, retrieves API versions, fetches transaction
    history for deduplication, and submits reimbursement claims.

    Attributes:
        base_url (str): The base URL for the MTC OutSystems enterprise server.
        csrf_token (str): The current CSRF token for session-authenticated requests.
                          Starts with INITIAL_CSRF_TOKEN and is updated after login.
        username (str): MTC username, loaded from the .env file.
        password (str): MTC password, loaded from the .env file.
        session (requests.Session): The session object used for making HTTP requests,
                                    maintaining cookies and headers across requests.
        _api_versions (Dict[str, str]): A cache for fetched API endpoint versions to avoid
                                       redundant lookups.
        module_version (str): The global module version token for the MTC application,
                              fetched during initialization.
        lookback_period_months (int): Number of months to look back when fetching
                                      transactions for duplicate checking. Loaded from .env.
        visit_id (str): Stores the 'osVisit' cookie value, obtained during session init.
        visitor_id (str): Stores the 'osVisitor' cookie value, obtained during session init.
    """

    def __init__(self) -> None:
        """
        Initializes the MTCClient.

        This involves loading configuration from .env, setting up the HTTP session,
        and attempting to log in to the MTC platform. If login fails, an error
        is logged and `login_failed` is set; it is not tried again in this run.
        """
        load_dotenv()  # Load environment variables from .env file

        self.base_url: str = "https://mtc.outsystemsenterprise.com"
        self.csrf_token: str = INITIAL_CSRF_TOKEN # Start with the hardcoded pre-login token
        self.username: str = os.getenv("MTC_USERNAME", "")
        self.password: str = os.getenv("MTC_PASSWORD", "")

        self.session: requests.Session = self._initialize_session_headers()
        self._api_versions: Dict[str, str] = {}
        self.transactions_screen: str = TRANSACTIONS_SCREEN
        self.module_version: str = ""
        self.visit_id: str = ""
        self.visitor_id: str = ""
        self.login_failed: bool = False
        # (start, transactions) of the last list fetched, shared by the sessions of one run
        self._transactions: Optional[Tuple[datetime, list]] = None

        try:
            self.lookback_period_months: int = int(os.getenv("LOOKBACK_PERIOD", "6"))
        except ValueError:
            logger.warning(
                "Invalid LOOKBACK_PERIOD in .env (must be an integer). Defaulting to 6 months."
            )
            self.lookback_period_months = 6

        # MTC returns exactly MaxRecords transactions, newest first, without pagination
        # (measured up to 473). The default stays below that measured range, so a cut-off
        # list is always recognisable: it then holds exactly this many transactions.
        try:
            self.max_transaction_records: int = max(
                int(os.getenv("MTC_MAX_RECORDS", str(DEFAULT_MAX_RECORDS))), 1)
        except ValueError:
            logger.warning(
                f"Invalid MTC_MAX_RECORDS in .env (must be an integer). Defaulting to {DEFAULT_MAX_RECORDS}."
            )
            self.max_transaction_records = DEFAULT_MAX_RECORDS

        # Older sessions are never submitted automatically: MTC claims cannot be withdrawn,
        # and old sessions are the ones most likely claimed by hand already. 0 disables this.
        try:
            self.max_session_age_days: int = max(int(os.getenv("MAX_SESSION_AGE_DAYS", "60")), 0)
        except ValueError:
            logger.warning(
                "Invalid MAX_SESSION_AGE_DAYS in .env (must be an integer). Defaulting to 60 days."
            )
            self.max_session_age_days = 60

        if not self.username or not self.password:
            logger.critical(
                "MTC_USERNAME or MTC_PASSWORD not found in .env file. "
                "MTCClient cannot operate without credentials."
            )
            self.login_failed = True
            return

        # Attempt to log in upon initialization.
        if not self.login():
            self.login_failed = True

    def _initialize_session_headers(self) -> requests.Session:
        """
        Creates and configures a requests.Session object with default HTTP headers
        mimicking a browser session.

        Returns:
            requests.Session: The configured session object.
        """
        session = requests.Session()
        session.mount(f"{self.base_url}/", MTCAdapter())  # see MTC_CERTIFICATE_NAME
        session.headers.update(
            {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36",
                "Accept": "application/json",
                "Content-Type": "application/json; charset=UTF-8",
                "sec-ch-ua-platform": "Windows",
                "sec-ch-ua": '"Chromium";v="136", "Google Chrome";v="136", "Not.A/Brand";v="99"',
                "sec-ch-ua-mobile": "?0",
                "Origin": self.base_url,
                "Referer": f"{self.base_url}/MultiTankcard/Login",  # Default Referer, updated contextually
                "Accept-Language": "en-US,en;q=0.9",
                "OutSystems-client-env": "browser",
            }
        )
        return session

    def _get_api_version(self, endpoint_key: str) -> str:
        """
        Retrieves the specific API version string for a given MTC endpoint.

        API versions are dynamically fetched by parsing MTC's JavaScript files.
        Fetched versions are cached in `self._api_versions` to prevent redundant requests.

        Args:
            endpoint_key: 'transactions', or a key (e.g., 'login', 'submit') corresponding
                          to an entry in the `API_PATTERNS` dictionary.

        Returns:
            The API version string for the specified endpoint.

        Raises:
            ValueError: If the `endpoint_key` is not defined in `API_PATTERNS` or
                        if the API version pattern cannot be found in the JS file.
            MTCError: If MTC's transactions screen cannot be found.
            requests.exceptions.RequestException: If fetching the JavaScript file fails.
        """
        if endpoint_key in self._api_versions:
            return self._api_versions[endpoint_key]

        if endpoint_key == "transactions":
            self._api_versions[endpoint_key] = self._find_transactions_api_version()
            return self._api_versions[endpoint_key]

        if endpoint_key not in API_PATTERNS:
            logger.error(f"Attempted to get API version for unknown endpoint: {endpoint_key}")
            raise ValueError(f"Invalid endpoint key provided for API version retrieval: {endpoint_key}")

        pattern, js_file_name = API_PATTERNS[endpoint_key]
        js_url = f"{self.base_url}/MultiTankcard/scripts/{js_file_name}"

        try:
            response = self.session.get(
                js_url,
                headers={
                    "Accept": "*/*",
                    "Sec-Fetch-Mode": "no-cors",
                    "Referer": f"{self.base_url}/MultiTankcard/"
                },
            )
            response.raise_for_status()
        except requests.exceptions.RequestException as e:
            logger.error(f"Failed to fetch JS file {js_url} for API version: {e}")
            raise

        match = re.search(pattern, response.text)
        if not match:
            logger.error(
                f"Could not find API version pattern in {js_file_name} for endpoint '{endpoint_key}'. "
                f"Pattern: {pattern}"
            )
            raise ValueError(f"API version for '{endpoint_key}' not found in {js_file_name}.")

        api_version = match.group(1)
        self._api_versions[endpoint_key] = api_version
        logger.debug(f"Fetched and cached API version for '{endpoint_key}': {api_version}")
        return api_version

    @property
    def transactions_url(self) -> str:
        """Where the transactions are fetched. Call _get_api_version('transactions') first: that
        finds the current name of the screen."""
        return (f"{self.base_url}/MultiTankcard/screenservices/OtmTrx_Transactions/Screen/"
                f"{self.transactions_screen}/DataActionGetTransactions")

    def _transactions_version_of(self, screen: str) -> Optional[str]:
        """The API version of DataActionGetTransactions on this screen, or None if MTC has no such
        screen or it does not list transactions. Other HTTP errors are raised."""
        response = self.session.get(
            f"{self.base_url}/MultiTankcard/scripts/OtmTrx_Transactions.Screen.{screen}.mvc.js",
            headers={"Accept": "*/*", "Sec-Fetch-Mode": "no-cors",
                     "Referer": f"{self.base_url}/MultiTankcard/"},
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        match = re.search(
            'DataActionGetTransactions", "screenservices/OtmTrx_Transactions/Screen/'
            + re.escape(screen) + '/DataActionGetTransactions", "([^"]+)"', response.text)
        return match.group(1) if match else None

    def _find_transactions_api_version(self) -> str:
        """
        The API version of the transactions list. If MTC renamed the screen, its new name is looked
        up in MTC's list of scripts and kept in `transactions_screen`.

        Raises:
            MTCError: If not exactly one screen lists transactions. Nothing is guessed, because
                      the duplicate check depends on this list.
            requests.exceptions.RequestException: For network or HTTP errors.
        """
        version = self._transactions_version_of(self.transactions_screen)
        if version:
            return version

        response = self.session.get(f"{self.base_url}/MultiTankcard/moduleservices/moduleinfo")
        response.raise_for_status()
        screens = sorted(set(re.findall(TRANSACTIONS_SCRIPT_PATTERN, response.text))
                         - {self.transactions_screen})
        found = {}
        for screen in screens:
            version = self._transactions_version_of(screen)
            if version:
                found[screen] = version
        if len(found) != 1:
            raise MTCError(
                f"MTC changed its website: the transactions screen '{self.transactions_screen}' is gone and "
                f"{'several screens' if found else 'no other screen'} could replace it"
                f"{' (' + ', '.join(found) + ')' if found else ''}. Nothing was submitted; "
                f"tesla_mtc needs an update.")
        [(screen, version)] = found.items()
        logger.warning(f"MTC renamed its transactions screen from '{self.transactions_screen}' to '{screen}'; "
                       f"using the new name.")
        self.transactions_screen = screen
        return version

    def _first_request(self, url: str) -> requests.Response:
        """
        The first request of a session, which carries no credentials. If MTC's certificate is
        not valid for MTC_CERTIFICATE_NAME (for example because MTC installed a certificate for
        its real host name), the rest of the session uses the normal certificate check instead.
        The certificate is always verified: when neither check passes, the run stops.
        """
        try:
            return self.session.get(url)
        except requests.exceptions.SSLError as e:
            logger.info(f"MTC's certificate is not valid for {MTC_CERTIFICATE_NAME} ({e}); "
                        f"retrying with the normal certificate check.")
            self.session.mount(f"{self.base_url}/", MTCAdapter(certificate_name=None))
            return self.session.get(url)

    def _perform_pre_login_calls(self) -> str:
        """
        Performs the initial sequence of HTTP calls required before attempting the main login.

        This involves:
        1. Fetching `moduleversioninfo` to get a `versionToken` and initial session cookies
           (`osVisit`, `osVisitor`).
        2. Calling `ActionGetAppStoreUrls` to prime other necessary cookies
           (`nr1Users`, `nr2Users` with an initial CSRF token) using `INITIAL_CSRF_TOKEN`.

        Returns:
            The main module version token (`versionToken`) required for subsequent API calls.

        Raises:
            ValueError: If essential tokens or cookies cannot be obtained.
            requests.exceptions.RequestException: For network or HTTP errors.
        """
        try:
            current_epoch_ms = int(time.time() * 1000)
            module_version_url = f"{self.base_url}/MultiTankcard/moduleservices/moduleversioninfo?{current_epoch_ms}"
            response = self._first_request(module_version_url)
            response.raise_for_status()

            self.visit_id = self.session.cookies.get("osVisit", "")
            self.visitor_id = self.session.cookies.get("osVisitor", "")
            if not (self.visit_id and self.visitor_id):
                logger.error("Failed to obtain 'osVisit' or 'osVisitor' cookies during pre-login.")
                raise ValueError("'osVisit'/'osVisitor' cookies are missing after moduleversioninfo call.")

            logger.debug("Pre-login: osVisit and osVisitor cookies received.")
            
            module_version_data = response.json()
            module_version = module_version_data.get("versionToken")
            if not module_version:
                logger.error("'versionToken' not found in moduleversioninfo response.")
                raise ValueError("Failed to obtain module version token from moduleversioninfo.")
            logger.debug(f"Pre-login: Fetched module version token: {module_version}")

            app_store_payload = {
                "versionInfo": {"moduleVersion": module_version, "apiVersion": self._get_api_version("appstoreurls")},
                "viewName": "*", 
                "inputParameters": {}
            }
            app_store_response = self.session.post(
                f"{self.base_url}/MultiTankcard/screenservices/OnTheMoveMultiTankcard_CW/ActionGetAppStoreUrls",
                json=app_store_payload,
                headers={
                    "X-CSRFToken": INITIAL_CSRF_TOKEN,
                    "Referer": f"{self.base_url}/MultiTankcard/Transactions"
                }
            )
            app_store_response.raise_for_status()
            logger.debug("Pre-login: ActionGetAppStoreUrls call successful.")
            logger.debug(f"Cookies after GetAppStoreUrls: {sorted(self.session.cookies.keys())}")
            return module_version

        except requests.exceptions.RequestException as e:
            logger.error(f"HTTP error during pre-login calls: {e}")
            raise
        except (KeyError, ValueError) as e: 
            logger.error(f"Data error during pre-login calls (e.g., missing JSON key): {e}")
            raise

    def login(self) -> bool:
        """
        Authenticates the client session with the MTC system.

        Orchestrates the login by:
        1. Executing pre-login calls via `_perform_pre_login_calls`.
        2. Sending the login request with credentials.
        3. On success, extracts the new dynamic CSRF token from the `nr2Users` cookie
           and updates `self.csrf_token` and session headers.

        Returns:
            True if login was successful and CSRF token updated, False otherwise.
        """
        try:
            self.module_version = self._perform_pre_login_calls()

            login_payload = {
                "versionInfo": {"moduleVersion": self.module_version, "apiVersion": self._get_api_version("login")},
                "viewName": "CommonMTC.Login", 
                "inputParameters": {
                    "Username": self.username,
                    "Password": self.password,
                    "KeepMeLoggedIn": True
                },
            }

            response = self.session.post(
                f"{self.base_url}/MultiTankcard/screenservices/OtmAcc_Account/ActionAppLogin",
                json=login_payload,
                headers={
                    "X-CSRFToken": INITIAL_CSRF_TOKEN, 
                    "Referer": f"{self.base_url}/MultiTankcard/Login"
                }
            )
            response.raise_for_status()
            result = response.json()

            if result.get("data", {}).get("Result") is not True:
                error_messages = result.get("data", {}).get("ErrorMessages", {}).get("List", [])
                error_text = error_messages[0].get("MessageText") if error_messages else "Unknown login error from API."
                logger.error(f"MTC Login failed: {error_text}")
                logger.debug(f"Full login failure response: {result}")
                return False

            logger.info("MTC Login successful.")

            nr2_users_cookie = self.session.cookies.get("nr2Users")
            if not nr2_users_cookie:
                logger.error("'nr2Users' cookie not found after successful login. Cannot retrieve CSRF token.")
                return False

            match = re.search(r"crf%3d(.*?)(?:%3b|$)", nr2_users_cookie)
            if not match:
                logger.error("Could not extract CSRF token pattern from 'nr2Users' cookie.")
                logger.debug(f"nr2Users cookie content: {nr2_users_cookie}")
                return False

            encoded_csrf_value = match.group(1)
            self.csrf_token = unquote(encoded_csrf_value)
            
            self.session.headers.update({"X-CSRFToken": self.csrf_token})
            logger.debug("New dynamic CSRF token configured for session.")
            
            return True

        except requests.exceptions.RequestException as e:
            logger.error(f"HTTP error during login process: {e}")
            if e.response is not None:
                logger.debug(f"Login error HTTP response content: {e.response.text}")
        except Exception as e:
            logger.error(f"An unexpected error occurred during login: {e}", exc_info=True)
        
        return False

    def _is_daily_limit_error(self, error_message: str) -> bool:
        """
        Checks if an MTC API error message indicates a daily submission limit.

        Args:
            error_message: The error message string from an API response.

        Returns:
            True if the message suggests a daily limit error, False otherwise.
        """
        return "deze transactie overschrijdt de voor uw pas" in error_message.lower()

    def _get_transactions(self, session_dt: datetime, allow_cache: bool) -> Tuple[list, bool]:
        """
        MTC's transactions, going back far enough to find an earlier claim for a session at session_dt.

        Args:
            session_dt: Start of the charging session.
            allow_cache: Whether the list fetched earlier in this run may be used.

        Returns:
            Tuple (list, bool): the transactions, newest first, and whether they came from the cache.

        Raises:
            MTCError: If MTC answers with an error, or with a list that cannot be checked for duplicates.
            requests.exceptions.RequestException: For network or HTTP errors.
        """
        now_utc = datetime.now(timezone.utc)
        start_dt_lookback = now_utc.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        for _ in range(self.lookback_period_months):
            first_of_current_month = start_dt_lookback.replace(day=1)
            start_dt_lookback = first_of_current_month - timedelta(days=1)
            start_dt_lookback = start_dt_lookback.replace(day=1)
        # Never stop short of the session itself: a session older than LOOKBACK_PERIOD
        # would otherwise not be recognised as claimed and be submitted again.
        session_lookback = (session_dt.astimezone(timezone.utc)
                            - timedelta(days=CLAIM_DATE_MARGIN_DAYS)).replace(
                                hour=0, minute=0, second=0, microsecond=0)
        start_dt_lookback = min(start_dt_lookback, session_lookback)

        if allow_cache and self._transactions is not None and self._transactions[0] <= start_dt_lookback:
            return self._transactions[1], True

        start_date_filter_api_str = start_dt_lookback.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'
        end_date_filter_api_str = now_utc.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'
        input_param_start_api_str = start_dt_lookback.strftime('%Y-%m-%d 00:00:00')
        input_param_end_api_str = now_utc.strftime('%Y-%m-%d 23:59:59')

        transactions_payload = {
            "versionInfo": {"moduleVersion": self.module_version, "apiVersion": self._get_api_version('transactions')},
            "viewName": "MainFlowMTC.Transactions",
            "screenData": {"variables": {
                "ShowSharePopup": False,
                "InputParameterString": f"{input_param_start_api_str}|{input_param_end_api_str}|0",
                "MaxRecords": self.max_transaction_records, "IsFirstLoad": True, "IsLoadMore": False,
                "PopupValues": {"IconClassName":"","Title":"","Content":"","ButtonText":"","ButtonEventPayload":"","AlternativeLinkText":"","AlternativeLinkPayload":"","SecondAlternativeText":"","SecondAlternativeLinkPayload":""},
                "IsShowNoClaimsPopup": False,
                "TransactionTypeIdCurrentFilter": "", "_transactionTypeIdCurrentFilterInDataFetchStatus": 1,
                "StartDateTimeCurrentFilter": start_date_filter_api_str, "_startDateTimeCurrentFilterInDataFetchStatus": 1,
                "EndDateTimeCurrentFilter": end_date_filter_api_str, "_endDateTimeCurrentFilterInDataFetchStatus": 1,
                "ForceRefreshList": 0, "_forceRefreshListInDataFetchStatus": 1
            }}
        }

        logger.debug(f"Fetching transactions for duplicate check. Payload snippet: viewName='{transactions_payload['viewName']}'")
        response = self.session.post(
            self.transactions_url,
            json=transactions_payload,
            headers={"Referer": f"{self.base_url}/MultiTankcard/Transactions"}
        )
        response.raise_for_status()
        transactions_data = response.json()

        if "exception" in transactions_data:
            api_exception_msg = transactions_data['exception'].get('message', str(transactions_data['exception']))
            logger.error(f"API error fetching transactions for duplicate check: {api_exception_msg}")
            raise MTCError(f"API error fetching transactions: {api_exception_msg}")

        # An unknown answer must never look like "not claimed yet": claims cannot be withdrawn
        try:
            transactions = transactions_data["data"]["Transactions"]["List"]
        except (KeyError, TypeError):
            transactions = None
        if not isinstance(transactions, list):
            raise MTCError("MTC's answer has no transactions list, so duplicates cannot be checked. "
                           "Nothing was submitted; tesla_mtc may need an update.")
        if transactions and not any("ClaimNote" in trx for trx in transactions):
            raise MTCError("MTC's transactions have no ClaimNote field, so duplicates cannot be checked. "
                           "Nothing was submitted; tesla_mtc may need an update.")
        logger.info(
            f"Checking {len(transactions)} MTC transactions since "
            f"{start_dt_lookback.date()} for duplicates."
        )
        if len(transactions) >= self.max_transaction_records:
            logger.warning(
                f"MTC returned the maximum of {self.max_transaction_records} transactions, so "
                f"older claims may be missing from the duplicate check. Sessions older than the "
                f"oldest returned transaction are not submitted. Raise MTC_MAX_RECORDS or lower "
                f"LOOKBACK_PERIOD."
            )
        self._transactions = (start_dt_lookback, transactions)
        return transactions, False

    def _reason_not_to_submit(self, claim_data: Dict[str, Any], session_dt: datetime,
                              transactions: list) -> Optional[Tuple[bool, str]]:
        """
        Checks a session against the MTC transactions and the safety limits.

        Returns:
            The result for submit_reimbursement when the session must not be submitted
            (already claimed, not checkable or too old), or None when it may be.
        """
        session_id = claim_data["chargeSessionId"]
        for trx in transactions:
            # Safely get both note fields and handle None types
            claim_note = str(trx.get("ClaimNote") or "")
            note = str(trx.get("Note") or "")

            # Check if the Tesla session ID exists anywhere in either field
            if session_id in claim_note or session_id in note:
                return True, (f"{Colors.WARNING}Duplicate claim found for session ID {session_id} "
                              f"(Location: {claim_data['location']}). Skipping submission.{Colors.ENDC}")

        # A full list may have been cut off before this session's claim: the newest
        # transactions come first, so only claims older than the oldest one can be missing.
        if len(transactions) >= self.max_transaction_records:
            oldest = _oldest_transaction_date(transactions)
            earliest_claim = session_dt - timedelta(days=CLAIM_DATE_MARGIN_DAYS)
            if oldest is None or oldest > earliest_claim:
                oldest_text = oldest.date().isoformat() if oldest else "unknown"
                return False, (f"{Colors.WARNING}Not submitted automatically: session {session_id} "
                               f"(Location: {claim_data['location']}) could not be checked for duplicates, "
                               f"because MTC returned the maximum of {self.max_transaction_records} "
                               f"transactions and the oldest is from {oldest_text}. Raise MTC_MAX_RECORDS "
                               f"or lower LOOKBACK_PERIOD, or check MTC and submit by hand.{Colors.ENDC}")

        age_days = (datetime.now(timezone.utc) - session_dt.astimezone(timezone.utc)).days
        if self.max_session_age_days and age_days > self.max_session_age_days:
            return False, (f"{Colors.WARNING}Not submitted automatically: session {session_id} "
                           f"(Location: {claim_data['location']}) is {age_days} days old, more than "
                           f"MAX_SESSION_AGE_DAYS={self.max_session_age_days}. Check MTC and submit by "
                           f"hand if it was not claimed yet.{Colors.ENDC}")
        return None

    def submit_reimbursement(self, claim_data: Dict[str, Any], max_attempts: int = 3,
                             load_invoice: Optional[Callable[[], Optional[str]]] = None) -> Tuple[bool, str]:
        """
        Submits a reimbursement claim to MTC.

        Steps:
        1. Validates session; re-logins if needed.
        2. Checks MTC's transactions for an earlier claim, using `chargeSessionId`.
        3. If there is none and MODE is LIVE, submits the claim.
        4. Handles daily submission limits by retrying with earlier dates.

        Once a claim may have reached MTC it is never sent again: claims cannot be withdrawn.

        Args:
            claim_data: Claim details:
                - "datetime" (str): ISO 8601 datetime string.
                - "chargeSessionId" (str): Unique session ID.
                - "total_price" (float): Transaction total.
                - "kwh_charged" (float): Energy in kWh.
                - "location" (str): Charging location.
                - "invoice_jpeg_base64" (str): Base64 JPEG invoice, unless load_invoice is given.
            max_attempts: Max retries for daily limit errors.
            load_invoice: Returns the invoice (None: there is none). Only called for a session
                that is not claimed yet.

        Returns:
            Tuple (bool, str): Success status and a descriptive message.
        """
        if self.login_failed:
            # Trying again with the same password could lock the account
            return False, "Not submitted: the MTC login failed."

        if not self.session.cookies.get("osVisitor") or \
           not self.csrf_token or \
           self.csrf_token == INITIAL_CSRF_TOKEN:
            logger.warning("Session invalid before submission. Attempting re-login.")
            if not self.login():
                self.login_failed = True
                return False, "Authentication required for submission, and re-login failed."

        try:
            original_claim_dt = datetime.fromisoformat(claim_data["datetime"])
        except ValueError:
            logger.error(f"Invalid 'datetime' in claim_data: '{claim_data['datetime']}'. Must be ISO 8601.")
            return False, f"Invalid datetime format: {claim_data['datetime']}"

        session_id = claim_data["chargeSessionId"]
        live = live_mode()
        current_submission_dt = original_claim_dt
        invoice = claim_data.get("invoice_jpeg_base64")

        for attempt_num in range(max_attempts):
            logger.info(
                f"Submission attempt {attempt_num + 1}/{max_attempts} for session "
                f"ID '{session_id}' with date {current_submission_dt.date()}"
            )
            try:
                # --- 1. Check for duplicates and the safety limits ---
                transactions, cached = self._get_transactions(original_claim_dt, allow_cache=attempt_num == 0)
                reason = self._reason_not_to_submit(claim_data, original_claim_dt, transactions)
                if reason:
                    return reason

                if not claim_data["total_price"] > 0:
                    return False, (f"{Colors.WARNING}Claim submission failed: session {session_id} has no "
                                   f"amount to claim.{Colors.ENDC}")

                if not invoice and load_invoice:
                    invoice = load_invoice()
                if not invoice:
                    return False, f"{Colors.WARNING}No invoice found, skipping.{Colors.ENDC}"

                if not live:
                    msg = (f"{Colors.OKCYAN}[DRY RUN] Would submit claim: Location='{claim_data['location']}' ({claim_data.get('countryCode', 'N/A')}), "
                           f"Amount=€{claim_data['total_price']:.2f}, Date='{current_submission_dt.isoformat()}', "
                           f"MTC Country='{claim_data['countryId']}', SessionID='{claim_data['chargeSessionId']}'{Colors.ENDC}")
                    return True, msg

                # Always decide on a fresh list right before a claim is really sent
                if cached:
                    transactions, _ = self._get_transactions(original_claim_dt, allow_cache=False)
                    reason = self._reason_not_to_submit(claim_data, original_claim_dt, transactions)
                    if reason:
                        return reason

                # --- 2. Submit the new claim ---
                # Prepare DateTransaction in UTC 'Z' format with milliseconds for the API
                utc_submission_dt = current_submission_dt.astimezone(timezone.utc)
                date_transaction_for_api = utc_submission_dt.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'

                claim_payload = {
                    "versionInfo": {"moduleVersion": self.module_version, "apiVersion": self._get_api_version('submit')},
                    "viewName": "MainFlowMTC.NewClaim", # Critical: From successful HAR
                    "inputParameters": {
                        "ClaimNew": {
                            "TransactionTypeId": "EV", "Iban": os.getenv("IBAN", ""),
                            "Amount": f"{claim_data['total_price']:.2f}", # Format as string with 2 decimals
                            "DateTransaction": date_transaction_for_api, # UTC Z-formatted string
                            "Mileage": 0, # Number, not string
                            "IsForeign": claim_data["isForeign"], "CountryId": claim_data["countryId"], "IsReplacement": False,
                            "Quantity": str(claim_data["kwh_charged"]), # String
                            "Description": claim_data["chargeSessionId"], # This is used as ClaimNote by MTC
                            "ProductCode": "10" # For electricity
                        },
                        "Attachment": {
                            "MimeType": "", # Empty string, as per successful HAR
                            "Binary": invoice
                        }
                    }
                }

                logger.info(f"Submitting claim with transaction date {date_transaction_for_api}")
                logger.debug(f"Claim submission payload snippet: viewName='{claim_payload['viewName']}', DateTransaction='{date_transaction_for_api}'")
                try:
                    response = self.session.post(
                        f"{self.base_url}/MultiTankcard/screenservices/OtmTrx_Transactions/Claim/ClaimForm/ActionClaim_Create",
                        json=claim_payload,
                        headers={"Referer": f"{self.base_url}/MultiTankcard/NewClaim"} # Critical: From successful HAR
                    )
                    response.raise_for_status()
                    data = response.json()["data"]
                    submitted, error_message = data["Success"], data.get("ErrorMessage")
                except Exception as e:
                    if _never_sent(e):
                        raise  # no connection was made, so trying again is safe
                    # No clear answer: the claim may have been submitted, and claims cannot
                    # be withdrawn, so never send it again in this run.
                    status = getattr(getattr(e, "response", None), "status_code", None)
                    msg = (f"{Colors.FAIL}Claim submission failed: MTC gave no clear answer "
                           f"({f'HTTP {status}' if status else type(e).__name__}) after the claim for "
                           f"session {session_id} was sent, so it may have been submitted. "
                           f"Check MTC before running again.{Colors.ENDC}")
                    return False, msg

                if submitted:
                    msg = (f"{Colors.OKGREEN}Successfully submitted claim: Location='{claim_data['location']}', "
                           f"Amount=€{claim_data['total_price']:.2f}, Submitted Date='{date_transaction_for_api}'{Colors.ENDC}")
                    return True, msg

                error_message = error_message or "Unknown error during submission."
                if self._is_daily_limit_error(error_message):
                    logger.warning(
                        f"Daily limit reached for date {current_submission_dt.date()}. Error: {error_message}"
                    )
                    if attempt_num < max_attempts - 1:
                        current_submission_dt -= timedelta(days=1)
                        logger.info(f"Retrying with new date: {current_submission_dt.date()}")
                        time.sleep(1) # Brief pause
                        continue # To the next iteration of the for loop (next attempt)
                    final_msg = f"{Colors.FAIL}Failed after {max_attempts} attempts due to daily limit: {error_message}{Colors.ENDC}"
                    return False, final_msg

                final_msg = f"{Colors.FAIL}Claim submission failed: {error_message} (Date tried: {current_submission_dt.isoformat()}){Colors.ENDC}"
                logger.debug(f"Full submission failure response: {data}")
                return False, final_msg

            except MTCError as e:
                return False, str(e)
            except requests.exceptions.RequestException as e:
                logger.error(f"HTTP error on submission attempt {attempt_num + 1} for date {current_submission_dt.date()}: {e}")
                if e.response is not None:
                    logger.debug(f"Error HTTP response content: {e.response.text}")
                if attempt_num == max_attempts - 1: # If this was the last attempt
                    return False, f"HTTP error on final submission attempt: {e}"
                time.sleep(1) # Wait before next attempt for HTTP errors too
            except Exception as e:
                logger.error(f"Unexpected error on submission attempt {attempt_num + 1} for date {current_submission_dt.date()}: {e}", exc_info=True)
                if attempt_num == max_attempts - 1:
                    return False, f"Unexpected error on final submission attempt: {e}"
                # Nothing was sent yet at this point, so the next attempt cannot claim twice

        # If the loop completes all attempts without a successful submission or explicit return
        logger.error(f"Failed to submit claim for session ID '{claim_data['chargeSessionId']}' after {max_attempts} attempts.")
        return False, f"Failed to submit claim after {max_attempts} attempts."
