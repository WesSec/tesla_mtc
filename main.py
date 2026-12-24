import os
import requests
import base64
from dotenv import load_dotenv
import uuid
from pdf2image import convert_from_bytes
import logging
import time
import token_store
from MTC import MTCClient
from util import Colors, HTTP_TIMEOUT
from version import __version__
from tqdm import tqdm


# MTC country mapping
MTC_COUNTRY_MAPPING = {
    'DE': 'D', # Germany
    'CH': 'CH', # Switzerland
    'IT': 'I',  # Italy
    'AT': 'A',   # Austria
    'BE': 'B',   # Belgium
    'FR': 'F',    # France
    'SI': 'SLO',   # Slovenia
    'HR': 'HR',   # Croatia
}


# Load environment variables
load_dotenv()

# GraphQL query for charging history
CHARGING_HISTORY_QUERY = """
query getChargingHistoryV2($pageNumber: Int!, $sortBy: String, $sortOrder: SortByEnum, $latestSession: Boolean) {
  me {
    charging {
      historyV2(
        pageNumber: $pageNumber
        sortBy: $sortBy
        sortOrder: $sortOrder
        latestSession: $latestSession
      ) {
        data {
          countryCode
          programType
          billingType
          vin
          isMsp
          credit {
            distance
            distanceUnit
          }
          chargingPackage {
            distance
            distanceUnit
            energyApplied
          }
          chargingVoucher {
            voucherValue
          }
          invoices {
            fileName
            contentId
            invoiceType
          }
          chargeSessionId
          siteLocationName
          chargeStartDateTime
          chargeStopDateTime
          unlatchDateTime
          fees {
            sessionFeeId
            feeType
            payorUid
            amountDue
            currencyCode
            pricingType
            usageBase
            usageTier1
            usageTier2
            usageTier3
            usageTier4
            rateBase
            rateTier1
            rateTier2
            rateTier3
            rateTier4
            totalTier1
            totalTier2
            totalTier3
            totalTier4
            uom
            isPaid
            uid
            totalBase
            totalDue
            netDue
            status
            showPeriods
            periods {
              sessionFeePeriodId
              startDateTime
              stopDateTime
              actualQuantity
              rate
            }
          }
          vehicleMakeType
          sessionId
          surveyCompleted
          surveyType
          postId
          cabinetId
          din
          isDcEnforced
          siteAmenities
          siteEntryLocation {
            latitude
            longitude
          }
          siteAddress {
            street
            streetNumber
            city
            district
            state
            countryCode
            country
            postalCode
          }
          sessionSource
          additionalNotes {
            left
            right
          }
        }
        totalResults
        hasMoreData
        pageNumber
      }
    }
  }
}
"""

class TeslaAuth:
    def __init__(self):
        self.auth_url = os.getenv('TESLA_AUTH_URL', 'https://auth.tesla.com/oauth2/v3')
        self.env_refresh_token = os.getenv('TESLA_REFRESH_TOKEN')
        self.refresh_token = token_store.load(self.env_refresh_token)
        self.client_id = os.getenv('TESLA_CLIENT_ID', 'ownerapi')
        self.scope = "openid offline_access vehicle_device_data vehicle_cmds vehicle_charging_cmds"
        
    def get_new_access_token(self):
        """Get new access token using refresh token"""
        try:
            data = {
                'grant_type': 'refresh_token',
                'client_id': self.client_id,
                'refresh_token': self.refresh_token,
                'scope': self.scope
            }
            
            response = requests.post(
                f"{self.auth_url}/token",
                data=data,
                timeout=HTTP_TIMEOUT,
                allow_redirects=False  # never pass the refresh token on to another address
            )
            if response.status_code == 401:
                logging.error("Tesla rejected the refresh token (expired or revoked). "
                              "Create a new one, put it in TESLA_REFRESH_TOKEN and recreate the container.")
            response.raise_for_status()
            
            tokens = response.json()
            access_token = tokens['access_token']  # an answer without one is not a refresh: save nothing
            # Tesla may replace the refresh token; keep the newest one for the next refresh and the next run
            self.refresh_token = tokens.get('refresh_token') or self.refresh_token
            token_store.save(self.env_refresh_token, self.refresh_token)
            return {
                'access_token': access_token,
                'refresh_token': self.refresh_token,
                'expires_in': tokens['expires_in']
            }
        except requests.exceptions.RequestException as e:
            logging.error(f"Error getting new access token: {e}")
            raise

class TeslaChargingAPI:
    def __init__(self):
        self.base_url = os.getenv('TESLA_API_URL', 'https://akamai-apigateway-charging-ownership.tesla.com')
        self.invoice_url = os.getenv('TESLA_INVOICE_URL', 'https://ownership.tesla.com/mobile-app/charging/invoice')
        self.vin = os.getenv('TESLA_VIN')
        self.device_country = os.getenv('DEVICE_COUNTRY', 'NL')
        self.device_language = os.getenv('DEVICE_LANGUAGE', 'nl')
        self.ttp_locale = os.getenv('TTP_LOCALE', 'nl_NL')
        
        # Initialize authentication
        self.auth = TeslaAuth()
        self.tokens = None
        self.token_expiry = 0

    def ensure_valid_token(self):
        """Ensure we have a valid access token"""
        current_time = time.time()
        
        if not self.tokens or current_time >= (self.token_expiry - 60):
            self.tokens = self.auth.get_new_access_token()
            self.token_expiry = current_time + self.tokens['expires_in']
            
        return self.tokens['access_token']

    def get_headers(self):
        """Get headers matching the Tesla app"""
        request_id = str(uuid.uuid4())
        return {
            'accept': '*/*',
            'x-tesla-user-agent': os.getenv('TESLA_USER_AGENT', 'TeslaApp/4.39.0-3019/8d0298041d/android/28'),
            'charset': 'utf-8',
            'cache-control': 'no-cache',
            'accept-language': self.device_language,
            'authorization': f'Bearer {self.ensure_valid_token()}',
            'x-txid': request_id,
            'x-request-id': request_id,
            'Content-Type': 'application/json',
            'User-Agent': 'okhttp/4.11.0'
        }

    def get_charging_history(self):
        """Fetch charging history from Tesla API"""
        try:
            params = {
                'deviceLanguage': self.device_language,
                'deviceCountry': self.device_country,
                'ttpLocale': self.ttp_locale,
                'vin': self.vin,
                'operationName': 'getChargingHistoryV2'
            }
            
            payload = {
                'query': CHARGING_HISTORY_QUERY,
                'variables': {
                    'sortBy': 'start_datetime',
                    'sortOrder': 'DESC',
                    'pageNumber': 1,
                    'latestSession': False
                },
                'operationName': 'getChargingHistoryV2'
            }
            
            response = requests.post(
                f"{self.base_url}/graphql",
                headers=self.get_headers(),
                params=params,
                json=payload,
                timeout=HTTP_TIMEOUT
            )
            
            if response.status_code != 200:
                logging.error(f"Error response: {response.status_code} - {response.text}")
            response.raise_for_status()
            
            return response.json()
        except requests.exceptions.RequestException as e:
            logging.error(f"Error fetching charging history: {e}")
            raise

    def get_invoice_pdf(self, invoice_id):
        """Download invoice PDF from Tesla API"""
        try:
            params = {
                'deviceCountry': self.device_country,
                'deviceLanguage': self.device_language,
                'ttpLocale': self.ttp_locale,
                'vin': self.vin
            }
            
            response = requests.get(
                f"{self.invoice_url}/{invoice_id}",
                headers=self.get_headers(),
                params=params,
                timeout=HTTP_TIMEOUT
            )
            response.raise_for_status()
            return response.content
        except requests.exceptions.RequestException as e:
            logging.error(f"Error downloading invoice: {e}")
            raise

    def convert_pdf_to_base64_jpeg(self, pdf_content):
        """Convert PDF content to base64 encoded JPEG"""
        try:
            # Convert PDF to image
            images = convert_from_bytes(pdf_content)
            if not images:
                return None
            
            # Get first page
            first_page = images[0]
            
            # Save to bytes
            import io
            img_byte_arr = io.BytesIO()
            first_page.save(img_byte_arr, format='JPEG')
            img_byte_arr = img_byte_arr.getvalue()
            
            # Convert to base64
            return base64.b64encode(img_byte_arr).decode()
        except Exception as e:
            logging.error(f"Error converting PDF to JPEG: {e}")
            return None

    def process_charging_sessions(self):
        """Process charging sessions and return structured data"""
        try:
            history = self.get_charging_history()
            
            if not history or 'data' not in history or 'me' not in history['data']:
                logging.error("Invalid response format")
                return []
            
            # Import skiplist check
            skip_file_path = os.path.join(os.path.dirname(__file__), 'skip.txt')
            skip_list = set()
            
            if os.path.exists(skip_file_path):
                with open(skip_file_path, 'r', encoding='utf-8') as f:
                    # Read lines, strip whitespace, ignore empty lines and comments
                    skip_list = {line.strip() for line in f if line.strip() and not line.startswith('#')}
                logging.info(f"Loaded {len(skip_list)} session IDs to skip from skip.txt.")
            else:
                logging.debug("No skip.txt found. Proceeding without a manual skip list.")
            
            sessions = []
            charging_data = history['data']['me']['charging']['historyV2']['data']
            max_sessions = int(os.getenv('MAX_SESSIONS', 1))
            
            # Process limited number of sessions
            for session in tqdm(charging_data[:max_sessions], desc="Pulling tesla information and invoices"):
                # Check session ID against skip list
                session_id = session.get('chargeSessionId')
                if session_id in skip_list:
                    logging.info(f"Session {session_id} found in skip.txt. Bypassing entirely.")
                    continue
                country_code = session.get('countryCode')

                is_foreign = False
                country_id = 'NL'

                if country_code == 'NL':
                    pass # Keep defaults
                elif country_code in MTC_COUNTRY_MAPPING:
                    is_foreign = True
                    country_id = MTC_COUNTRY_MAPPING[country_code]
                else:
                    # Handle unknown country codes
                    country_name = session.get('siteAddress', {}).get('country', country_code)
                    logging.warning(f"Invoice found for country '{country_name}' ({country_code}), but a mapping to an MTC country code is not configured.")
                    
                    action = os.getenv('UNKNOWN_COUNTRY_ACTION', 'PROMPT').upper()

                    if action == 'SKIP':
                        logging.info(f"Auto-skipping invoice from '{country_name}' due to UNKNOWN_COUNTRY_ACTION=SKIP.")
                        continue
                    elif action == 'DUTCH':
                        is_foreign = False
                        country_id = 'NL'
                        logging.info(f"Auto-processing invoice from '{country_name}' as a Dutch invoice due to UNKNOWN_COUNTRY_ACTION=DUTCH.")
                    else:
                        # Fallback to PROMPT
                        try:
                            print("To add support, please open a GitHub issue at: https://github.com/WesSec/tesla_mtc/issues")
                            while True:
                                choice = input("Would you like to:\n  (1) Reimburse this as a Dutch invoice\n  (2) Skip this invoice\nEnter your choice (1 or 2): ")
                                if choice == '1':
                                    is_foreign = False
                                    country_id = 'NL'
                                    logging.info(f"User chose to process invoice from '{country_name}' as a Dutch invoice.")
                                    break
                                elif choice == '2':
                                    logging.info(f"User chose to skip invoice from '{country_name}'.")
                                    break
                                else:
                                    print("Invalid input. Please enter 1 or 2.")
                            
                            if choice == '2':
                                continue
                        except EOFError:
                            logging.error(f"No interactive terminal found. Auto-skipping invoice from '{country_name}'.")
                            logging.info("Tip: Set UNKNOWN_COUNTRY_ACTION=SKIP in your .env file to suppress this error.")
                            continue

                processed_session = {
                    'datetime': session['chargeStartDateTime'],
                    'location': session['siteLocationName'],
                    'chargeSessionId': session['chargeSessionId'],
                    'kwh_charged': 0,
                    'total_price': 0,
                    'currency': None,
                    'invoice_jpeg_base64': None,
                    'countryCode': country_code,
                    'isForeign': is_foreign,
                    'countryId': country_id
                }
                
                # Process fees
                if session.get('fees'):
                    for fee in session['fees']:
                        if fee.get('feeType') == 'CHARGING':
                            processed_session['kwh_charged'] = fee.get('usageBase', 0)
                            processed_session['total_price'] = fee.get('totalDue', 0)
                            processed_session['currency'] = fee.get('currencyCode')
                
                currency = processed_session.get('currency')
                if currency and currency.upper() != 'EUR' and processed_session.get('total_price', 0) > 0:
                    logging.warning(f"Skipping invoice from {session.get('siteLocationName')}: Currency is {currency}, but MTC requires EUR.")
                    logging.info("Please calculate the exchange rate and submit this claim manually to MTC.")
                    continue
                
                # Process invoice if available
                if session.get('invoices'):
                    for invoice in session['invoices']:
                        if invoice.get('contentId'):
                            try:
                                pdf_content = self.get_invoice_pdf(invoice['contentId'])
                                processed_session['invoice_jpeg_base64'] = self.convert_pdf_to_base64_jpeg(pdf_content)
                            except Exception as e:
                                logging.error(f"Error processing invoice: {e}")
                
                sessions.append(processed_session)
            
            return sessions
            
        except Exception as e:
            logging.error(f"Error processing charging sessions: {e}")
            raise


def submit_to_mtc(session_data):
    """
    Submit reimbursement to MTC using the provided session data
    Args:
        session_data: Dictionary containing:
            - datetime: ISO format datetime
            - location: charging location
            - chargeSessionID: unique session ID for checking duplicates
            - kwh_charged: amount of kWh charged
            - total_price: price in EUR
            - currency: currency code
            - invoice_jpeg_base64: base64 encoded JPEG of invoice
    Returns:
        bool: True if submission successful, False otherwise
    """
    client = MTCClient()
    return client.submit_reimbursement(session_data)

def main():
    # Set up logging with a cleaner format
    logging.basicConfig(
        level=os.getenv('LOG_LEVEL', 'INFO'),
        format='%(asctime)s [%(levelname)s] %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S'
    )
    
    try:
        logging.info(f"Starting Tesla charging session processing (tesla_mtc {__version__})")
        api = TeslaChargingAPI()
        sessions = api.process_charging_sessions()
        
        if not sessions:
            logging.warning("No charging sessions found to process")
            return

        logging.info(f"Found {len(sessions)} charging sessions to process")
        
        mtc_client = MTCClient()
        
        
        
        # Process each session
        for session in sessions:
            logging.info(f"\n{Colors.HEADER}--- Processing Session ---{Colors.ENDC}")
            logging.info(f"Location: {Colors.BOLD}{session['location']}{Colors.ENDC} on {session['datetime']}")
            logging.info(f"Details:  {Colors.OKBLUE}{session['kwh_charged']:.3f} kWh, {session['currency']} {session['total_price']:.2f}{Colors.ENDC}")
            
            if not session.get('invoice_jpeg_base64'):
                logging.warning(f"{Colors.WARNING}No invoice found, skipping.{Colors.ENDC}")
                continue

            # MTCClient now returns colored messages
            success, message = mtc_client.submit_reimbursement(session)

            # The message from the client is already colored and formatted.
            # We just need to decide the log level based on success.
            if success:
                logging.info(message)
            else:
                logging.warning(message)
        
    except Exception as e:
        logging.error(f"Process failed: {str(e)}")
        raise

if __name__ == "__main__":
    main()