import logging
import json
import os
import re
import asyncio
from typing import Optional, Dict, Tuple
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from functools import wraps

from dateutil import parser as date_parser
from dateutil.relativedelta import relativedelta
from dotenv import load_dotenv
import hashlib
# Supabase import removed - agent now uses backend APIs exclusively
import httpx

from livekit import api
from livekit.protocol.sip import TransferSIPParticipantRequest
from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    BackgroundAudioPlayer,
    AudioConfig,
    BuiltinAudioClip,
    JobContext,
    JobProcess,
    RunContext,
    WorkerOptions,
    cli,
    metrics,
)
from livekit.agents.job import get_job_context
from livekit.agents.llm import function_tool
from livekit.agents.voice import room_io, MetricsCollectedEvent
from livekit.agents.voice.events import ConversationItemAddedEvent, UserStateChangedEvent
from livekit.plugins import openai, deepgram, cartesia, silero, noise_cancellation
from livekit.plugins.turn_detector.multilingual import MultilingualModel

# --- CONSTANTS ---
DEFAULT_APPOINTMENT_DURATION_MINUTES = 30  # Fallback if service type duration not available

# Retry configuration
MAX_RETRIES = 3
INITIAL_RETRY_DELAY = 0.1  # 100ms
MAX_RETRY_DELAY = 2.0  # 2 seconds

# Cache configuration
CACHE_TTL_SECONDS = 300  # 5 minutes cache for agent config
API_TIMEOUT_SECONDS = 10.0  # Timeout for backend API calls

# Fallback voice ID for Cartesia TTS (used when user's voice_id is empty or invalid)
FALLBACK_VOICE_ID = "829ccd10-f8b3-43cd-b8a0-4aeaa81f3b30"


# --- METRICS COLLECTOR ---
class MetricsCollector:
    """Simple metrics collector for production monitoring"""
    
    def __init__(self):
        self.metrics = {
            "api_calls": 0,
            "api_errors": 0,
            "api_latency_ms": [],
            "db_queries": 0,
            "db_errors": 0,
            "cache_hits": 0,
            "cache_misses": 0,
        }
    
    def record_api_call(self, endpoint: str, duration_ms: float, success: bool):
        self.metrics["api_calls"] += 1
        self.metrics["api_latency_ms"].append(duration_ms)
        if not success:
            self.metrics["api_errors"] += 1
        # Log slow requests (> 2 seconds)
        if duration_ms > 2000:
            logger.warning(f"Slow API call: {endpoint} took {duration_ms:.0f}ms")
    
    def record_db_query(self, success: bool = True):
        self.metrics["db_queries"] += 1
        if not success:
            self.metrics["db_errors"] += 1
    
    def record_cache_hit(self):
        self.metrics["cache_hits"] += 1
    
    def record_cache_miss(self):
        self.metrics["cache_misses"] += 1
    
    def get_summary(self) -> dict:
        latencies = self.metrics["api_latency_ms"]
        avg_latency = sum(latencies) / len(latencies) if latencies else 0
        total_cache = self.metrics["cache_hits"] + self.metrics["cache_misses"]
        
        return {
            "api_calls": self.metrics["api_calls"],
            "api_errors": self.metrics["api_errors"],
            "api_error_rate": round(self.metrics["api_errors"] / max(1, self.metrics["api_calls"]), 3),
            "avg_api_latency_ms": round(avg_latency, 1),
            "db_queries": self.metrics["db_queries"],
            "db_errors": self.metrics["db_errors"],
            "cache_hit_rate": round(self.metrics["cache_hits"] / max(1, total_cache), 3),
        }


# --- INPUT VALIDATION ---
def validate_date_input(date_str: str) -> Tuple[bool, str]:
    """
    Validate date is in correct format and within reasonable range.
    Returns (is_valid, error_message).
    """
    if not date_str or not date_str.strip():
        return False, "I didn't catch the date. Could you say it like 'January 15th' or 'next Tuesday'?"
    
    try:
        date_obj = datetime.strptime(date_str.strip(), "%Y-%m-%d").date()
        today = datetime.now().date()
        
        # Check date is not in the past
        if date_obj < today:
            return False, "That date has already passed. Would you like to schedule for a future date?"
        
        # Check date is within reasonable range (1 year)
        max_future = today + timedelta(days=365)
        if date_obj > max_future:
            return False, "I can only book appointments up to a year in advance. Would you like a closer date?"
        
        return True, ""
    except ValueError:
        return False, "I didn't quite catch that date. Could you say it like 'January 15th' or 'next Tuesday'?"


def sanitize_input(text: str, max_length: int = 200) -> str:
    """Sanitize user input to prevent issues and limit length."""
    if not text:
        return ""
    # Remove control characters, keep printable and whitespace
    text = ''.join(char for char in text if char.isprintable() or char.isspace())
    # Truncate and strip
    return text[:max_length].strip()

# --- CONFIGURATION ---
load_dotenv(dotenv_path=".env.local")

# ✅ Ensure logs actually show up (stdout handler)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)

logger = logging.getLogger("dental-agent")
logger.setLevel(logging.INFO)

# --- RETRY DECORATOR ---
def async_retry(max_retries: int = MAX_RETRIES, initial_delay: float = INITIAL_RETRY_DELAY,
                max_delay: float = MAX_RETRY_DELAY,
                exceptions: tuple = (Exception,)):
    """
    Decorator to retry async functions with exponential backoff.

    Args:
        max_retries: Maximum number of retry attempts
        initial_delay: Initial delay between retries in seconds
        max_delay: Maximum delay between retries in seconds
        exceptions: Tuple of exception types to catch and retry
    """
    def decorator(func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            delay = initial_delay
            last_exception = None

            for attempt in range(max_retries + 1):
                try:
                    return await func(*args, **kwargs)
                except exceptions as e:
                    last_exception = e

                    # Don't retry on the last attempt
                    if attempt == max_retries:
                        logger.error(f"{func.__name__} failed after {max_retries} retries: {e}")
                        raise

                    # Log retry attempt
                    logger.warning(f"{func.__name__} attempt {attempt + 1} failed: {e}. Retrying in {delay}s...")

                    # Wait before retrying
                    await asyncio.sleep(delay)

                    # Exponential backoff with jitter
                    delay = min(delay * 2, max_delay)

            # Should never reach here, but just in case
            raise last_exception

        return wrapper
    return decorator


# --- TEXT UTILITIES ---
def format_date_for_speech(date_str: str) -> str:
    """
    Convert ISO date (YYYY-MM-DD) to natural speech format.
    
    Examples:
    - "1997-10-21" -> "October 21st, 1997"
    - "2026-01-13" -> "January 13th, 2026"
    """
    try:
        date_obj = datetime.strptime(date_str, "%Y-%m-%d")
        day = date_obj.day
        # Handle special cases: 11th, 12th, 13th
        if 11 <= day <= 13:
            suffix = "th"
        else:
            # Get last digit
            last_digit = day % 10
            suffix = {1: "st", 2: "nd", 3: "rd"}.get(last_digit, "th")
        return date_obj.strftime(f"%B {day}{suffix}, %Y")
    except (ValueError, AttributeError):
        return date_str

def format_time_for_speech(time_str: str) -> str:
    """
    Convert 24-hour time (HH:MM:SS or HH:MM) to conversational format.
    
    Examples:
    - "14:30:00" -> "2:30 PM"
    - "09:00:00" -> "9:00 AM"
    - "12:00:00" -> "12:00 PM" (noon)
    - "00:00:00" -> "12:00 AM" (midnight)
    """
    try:
        # Handle both HH:MM:SS and HH:MM formats
        if len(time_str.split(':')) == 2:
            time_obj = datetime.strptime(time_str, "%H:%M").time()
        else:
            time_obj = datetime.strptime(time_str, "%H:%M:%S").time()
        
        # Format as 12-hour with AM/PM, remove leading zeros
        formatted = time_obj.strftime("%I:%M %p").lstrip("0")
        # Fix " 0" -> " " (e.g., " 0:30 PM" -> "12:30 PM")
        formatted = formatted.replace(" 0", " ")
        return formatted
    except (ValueError, AttributeError):
        return time_str

def normalize_text_for_tts(text: str) -> str:
    """
    Normalize text for TTS compatibility by converting Unicode characters to ASCII equivalents.
    
    Cartesia TTS can fail on certain Unicode characters like em dashes (—), so we convert them
    to ASCII equivalents for better compatibility.
    
    Args:
        text: Input text that may contain Unicode characters
    
    Returns:
        Normalized text with Unicode characters converted to ASCII
    """
    if not text:
        return text
    
    # Convert em dash (—) to regular hyphen (-) or comma (,)
    # Em dash after single word like "Hi—I'm" becomes "Hi, I'm"
    text = re.sub(r'([a-zA-Z])—([a-zA-Z])', r'\1, \2', text)  # "Hi—I'm" -> "Hi, I'm"
    text = text.replace('—', '-')  # Other em dashes become hyphens
    
    # Convert en dash (–) to hyphen
    text = text.replace('–', '-')
    
    # Convert curly quotes to straight quotes using explicit Unicode codepoints
    # This ensures correct behavior regardless of file encoding
    text = text.replace('\u201c', '"').replace('\u201d', '"')  # " " → "
    text = text.replace('\u2018', "'").replace('\u2019', "'")  # ' ' → '
    
    # Convert ellipsis (…) to three periods
    text = text.replace('…', '...')
    
    return text

# --- PHONE NUMBER UTILITIES ---
def normalize_phone_number(phone: str) -> str:
    """
    Normalize phone number by adding US country code (+1) if missing.
    
    Examples:
    - "2544474042" -> "+12544474042"
    - "+12544474042" -> "+12544474042" (already has country code)
    - "1-254-447-4042" -> "+12544474042"
    - "(254) 447-4042" -> "+12544474042"
    """
    if not phone or not phone.strip():
        return phone
    
    phone = phone.strip()
    
    # Remove common formatting characters (spaces, dashes, parentheses, dots)
    phone_cleaned = re.sub(r'[\s\-\(\)\.]', '', phone)
    
    # If it already starts with +1 or 1, keep it
    if phone_cleaned.startswith('+1'):
        return phone_cleaned
    elif phone_cleaned.startswith('1') and len(phone_cleaned) == 11:
        # Has country code without +
        return '+' + phone_cleaned
    elif len(phone_cleaned) == 10:
        # 10-digit US number, add +1
        return '+1' + phone_cleaned
    else:
        # Already has international format or unusual format, return as is
        return phone_cleaned if phone_cleaned.startswith('+') else phone

def extract_phone_from_room_name(room_name: str) -> Optional[str]:
    """
    Extract phone number from room name format: CALL_+12544474042_U8dHC4LwHFRC
    Returns the phone number if found, None otherwise.
    """
    if not room_name:
        return None
    
    # Pattern: CALL_ followed by phone number (with optional +) followed by underscore
    # Examples: CALL_+12544474042_xxx, CALL_12544474042_xxx
    match = re.search(r'CALL_(\+?1?\d{10,})_', room_name)
    if match:
        phone = match.group(1)
        # Normalize the extracted phone number
        return normalize_phone_number(phone)
    
    return None

# --- DATE PARSING UTILITIES ---
def parse_date_string(date_str: str, timezone: Optional[str] = None) -> str:
    """
    Parse natural language date strings to ISO format (YYYY-MM-DD).
    """
    date_str = date_str.strip()

    tz = ZoneInfo(timezone) if timezone else ZoneInfo("UTC")
    today = datetime.now(tz).date()

    date_str_lower = date_str.lower()

    if date_str_lower == "today":
        return today.isoformat()
    elif date_str_lower == "tomorrow":
        return (today + timedelta(days=1)).isoformat()
    elif date_str_lower.startswith("next "):
        date_str = date_str_lower.replace("next ", "").strip()
        if "week" in date_str:
            base_date = today + timedelta(days=7)
            date_str = date_str.replace("week ", "").strip()
        else:
            base_date = today + timedelta(days=7)

        try:
            parsed_date = date_parser.parse(date_str, default=base_date)
            if parsed_date.date() < base_date:
                parsed_date = parsed_date + relativedelta(weeks=1)
            return parsed_date.date().isoformat()
        except Exception:
            pass

    try:
        default_dt = datetime.now(tz) if timezone else datetime.now()
        parsed_date = date_parser.parse(date_str, fuzzy=True, default=default_dt)
        return parsed_date.date().isoformat()
    except Exception as e:
        logger.error(f"Failed to parse date string '{date_str}': {e}")
        raise ValueError(
            f"Could not understand the date '{date_str}'. Please specify a date like 'January 15th' or 'next Tuesday'."
        )


def parse_time_slot(time_slot_str: str, timezone: Optional[str] = None) -> Tuple[str, str]:
    """
    Parse time slot string to extract date and time.
    
    The time_slot_str should contain both date and time information.
    Examples:
    - "January 6, 2026 12:30 PM"
    - "next Tuesday at 2:00 PM"
    - "tomorrow at 10:00 AM"
    - "2026-01-06 12:30 PM"
    - "2026-01-06 12:30:00"
    """
    if not time_slot_str or not time_slot_str.strip():
        raise ValueError("Time slot string cannot be empty. Must include both date and time.")
    
    time_slot_str = time_slot_str.strip()
    
    # Pattern to match time (e.g., "12:30 PM", "2:00 AM", "14:30", "09:00:00")
    # Matches HH:MM with optional :SS and optional AM/PM
    time_pattern = r"(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(AM|PM)?"
    time_match = re.search(time_pattern, time_slot_str, re.IGNORECASE)

    time_str = None
    if time_match:
        hour = int(time_match.group(1))
        minute = int(time_match.group(2))
        # seconds = time_match.group(3)  # Not used but matched
        am_pm = time_match.group(4)

        if am_pm:
            am_pm = am_pm.upper()
            if am_pm == "PM" and hour != 12:
                hour += 12
            elif am_pm == "AM" and hour == 12:
                hour = 0

        time_str = f"{hour:02d}:{minute:02d}:00"
        # Remove the time pattern from the string to get the date part
        # Use a pattern that matches the full time including optional seconds
        full_time_pattern = r"\d{1,2}:\d{2}(?::\d{2})?\s*(?:AM|PM)?"
        date_part = re.sub(full_time_pattern, "", time_slot_str, flags=re.IGNORECASE).strip()
        # Clean up common separators like "at", "on"
        date_part = re.sub(r"\s+(at|on)\s+", " ", date_part, flags=re.IGNORECASE).strip()
    else:
        date_part = time_slot_str

    # If date_part is empty or only contains punctuation/whitespace after removing time, raise error
    cleaned_date_part = date_part.replace(":", "").replace("-", "").replace("/", "").strip()
    if not date_part or not cleaned_date_part:
        raise ValueError(
            f"Could not extract date from '{time_slot_str}'. "
            "The time slot must include both date and time (e.g., '2026-01-22 09:00:00' or 'January 6, 2026 12:30 PM')."
        )

    # Parse the date part (handles relative dates like "tomorrow", "next Tuesday")
    try:
        date_str = parse_date_string(date_part, timezone=timezone)
    except ValueError as e:
        raise ValueError(
            f"Could not understand the date in '{time_slot_str}'. "
            f"Error: {str(e)}. "
            "Please provide the full date and time together (e.g., '2026-01-22 09:00:00' or 'January 6, 2026 12:30 PM')."
        )

    if not time_str:
        raise ValueError(
            f"Could not extract time from '{time_slot_str}'. "
            "Please include a time like '10:00 AM' or '10:00:00' along with the date."
        )

    return (date_str, time_str)


# --- DATABASE LAYER ---
class DatabaseHelper:
    """
    Handles all interactions with the backend API (no direct database access).
    All operations are scoped to a specific organization_id for multi-tenancy.
    Initialized with agent_id (from metadata), which is resolved to organization_id.
    
    SECURITY: This class uses backend APIs exclusively. No direct database access.
    The agent only needs AGENT_API_KEY, not SUPABASE_SERVICE_ROLE_KEY.
    
    Features:
    - Caching for agent config (5-minute TTL)
    - Metrics collection for monitoring
    - Automatic retry with exponential backoff
    - Structured logging with correlation IDs
    - Idempotency keys for write operations
    """

    def __init__(self, agent_id: str, organization_id: Optional[str] = None):
        self.agent_id = agent_id
        self.organization_id: Optional[str] = organization_id
        self.location_id: Optional[str] = None
        self.organization_timezone: Optional[str] = None
        self.organization_transfer_number: Optional[str] = None

        # Call tracking
        self._call_id: Optional[str] = None
        
        # Caching
        self._config_cache: Optional[Dict[str, str]] = None
        self._config_cache_time: Optional[datetime] = None
        
        # Metrics
        self.metrics = MetricsCollector()

    async def get_agent_config(self) -> Dict[str, str]:
        """Get agent configuration with caching (5-minute TTL)."""
        # Check cache first
        if self._config_cache and self._config_cache_time:
            cache_age = (datetime.now() - self._config_cache_time).total_seconds()
            if cache_age < CACHE_TTL_SECONDS:
                self.metrics.record_cache_hit()
                logger.debug(f"Using cached agent config (age: {cache_age:.1f}s)")
                return self._config_cache
        
        self.metrics.record_cache_miss()
        
        # Cache miss - fetch from backend API (no direct DB access)
        try:
            config = await self._fetch_agent_config_from_api()
            self._config_cache = config
            self._config_cache_time = datetime.now()
            return config
        except Exception as e:
            # If cache exists but expired, return stale cache on error (resilience)
            if self._config_cache:
                logger.warning(f"API fetch failed, using stale cache: {e}")
                return self._config_cache
            logger.error(f"Error fetching agent config: {e}")
            return self._get_fallback_config()

    @async_retry(max_retries=2, exceptions=(Exception,))
    async def _fetch_agent_config_from_api(self) -> Dict[str, str]:
        """Fetch agent config from backend API (no direct DB access)."""
        import time
        start_time = time.time()
        
        backend_url = os.getenv("BACKEND_URL", "http://localhost:8000")
        api_key = os.getenv("AGENT_API_KEY")

        # Auto-convert HTTP to HTTPS for ngrok URLs
        if backend_url.startswith("http://") and "ngrok" in backend_url:
            backend_url = backend_url.replace("http://", "https://", 1)

        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=API_TIMEOUT_SECONDS) as client:
                headers = {"Content-Type": "application/json"}
                if api_key:
                    headers["X-API-Key"] = api_key

                response = await client.get(
                    f"{backend_url}/agents/agent/config",
                    params={"agent_id": self.agent_id},
                    headers=headers,
                )

            duration_ms = (time.time() - start_time) * 1000
            self.metrics.record_api_call("agents/agent/config", duration_ms, response.status_code == 200)

            if response.status_code == 200:
                data = response.json()

                # Store organization and location details
                self.organization_id = data.get("organization_id")
                self.location_id = data.get("location_id")
                org_data = data.get("organization", {})
                location_data = data.get("location", {})
                self.organization_timezone = location_data.get("timezone") or org_data.get("timezone", "UTC")
                self.organization_transfer_number = location_data.get("phone_number") or org_data.get("transfer_number")

                logger.info(
                    f"agent_config_loaded | agent_id={self.agent_id} | "
                    f"org_id={self.organization_id} | location_id={self.location_id} | latency_ms={duration_ms:.0f}"
                )

                return {
                    "system_prompt": data.get("system_prompt", ""),
                    "first_message": data.get("first_message", ""),
                    "voice_id": data.get("voice_id"),
                    "office_name": data.get("office_name") or org_data.get("name", "Dental Office"),
                    "agent_name": data.get("agent_name", "Assistant"),
                }
            else:
                logger.warning(
                    f"agent_config_api_error | status={response.status_code} | "
                    f"agent_id={self.agent_id}"
                )
                return self._get_fallback_config()

        except Exception as e:
            logger.error(f"agent_config_exception | error={str(e)[:100]} | agent_id={self.agent_id}")
            return self._get_fallback_config()

    def _get_fallback_config(self) -> Dict[str, str]:
        return {
            "system_prompt": "You are a helpful appointment scheduling assistant for a dental office. Be professional, friendly, and efficient.",
            "first_message": "Thank you for calling. This is your dental office assistant. How may I help you today?",
            "voice_id": None,
            "office_name": "Dental Office",
            "agent_name": "Assistant",
        }

    def _ensure_organization_id(self) -> str:
        if not self.organization_id:
            raise RuntimeError(
                f"Organization ID not resolved for agent {self.agent_id}. Call get_agent_config() first."
            )
        return self.organization_id

    def _ensure_location_id(self) -> str:
        if not self.location_id:
            raise RuntimeError(
                f"Location ID not resolved for agent {self.agent_id}. Call get_agent_config() first."
            )
        return self.location_id

    def get_transfer_number(self) -> Optional[str]:
        """Get the transfer number for this organization."""
        return self.organization_transfer_number

    # =========================================================================
    # Patient API methods (no direct Supabase access)
    # =========================================================================
    
    @async_retry(max_retries=2, exceptions=(Exception,))
    async def lookup_patient_via_api(
        self,
        phone: Optional[str] = None,
        email: Optional[str] = None,
        name: Optional[str] = None,
        dob: Optional[str] = None,
    ) -> Dict:
        """
        Look up a patient via backend API.
        Returns dict with: found, multiple, count, message, patient
        """
        import time
        start_time = time.time()
        
        backend_url = os.getenv("BACKEND_URL", "http://localhost:8000")
        api_key = os.getenv("AGENT_API_KEY")

        if backend_url.startswith("http://") and "ngrok" in backend_url:
            backend_url = backend_url.replace("http://", "https://", 1)

        try:
            organization_id = self._ensure_organization_id()
            location_id = self._ensure_location_id()
            ctx = self._log_context()

            payload = {
                "organization_id": organization_id,
                "location_id": location_id
            }
            if phone:
                payload["phone"] = normalize_phone_number(phone)
            if email:
                payload["email"] = email.lower().strip()
            if name:
                payload["name"] = name.strip()
            if dob:
                payload["dob"] = dob

            async with httpx.AsyncClient(follow_redirects=True, timeout=API_TIMEOUT_SECONDS) as client:
                headers = {"Content-Type": "application/json"}
                if api_key:
                    headers["X-API-Key"] = api_key

                response = await client.post(
                    f"{backend_url}/patients/agent/lookup",
                    json=payload,
                    headers=headers,
                )

                duration_ms = (time.time() - start_time) * 1000
                self.metrics.record_api_call("patients/agent/lookup", duration_ms, response.status_code == 200)

                if response.status_code == 200:
                    data = response.json()
                    logger.info(
                        f"patient_lookup_api | found={data.get('found')} | "
                        f"multiple={data.get('multiple')} | latency_ms={duration_ms:.0f} | "
                        f"agent_id={ctx['agent_id']} | call_id={ctx['call_id']}"
                    )
                    return data
                else:
                    logger.warning(
                        f"patient_lookup_api_error | status={response.status_code} | "
                        f"agent_id={ctx['agent_id']}"
                    )
                    return {"found": False, "multiple": False, "count": 0, "message": "API error", "patient": None}

        except Exception as e:
            ctx = self._log_context()
            logger.error(f"patient_lookup_exception | error={str(e)[:100]} | agent_id={ctx['agent_id']}")
            return {"found": False, "multiple": False, "count": 0, "message": str(e), "patient": None}

    @async_retry(max_retries=2, exceptions=(Exception,))
    async def create_patient_via_api(
        self,
        full_name: str,
        dob: str,
        phone: Optional[str] = None,
        email: Optional[str] = None,
    ) -> Tuple[bool, str, Optional[Dict]]:
        """
        Create a new patient via backend API.
        Returns tuple: (success, message, patient_data)
        """
        import time
        start_time = time.time()
        
        backend_url = os.getenv("BACKEND_URL", "http://localhost:8000")
        api_key = os.getenv("AGENT_API_KEY")

        if backend_url.startswith("http://") and "ngrok" in backend_url:
            backend_url = backend_url.replace("http://", "https://", 1)

        try:
            organization_id = self._ensure_organization_id()
            location_id = self._ensure_location_id()
            ctx = self._log_context()

            payload = {
                "organization_id": organization_id,
                "location_id": location_id,
                "full_name": full_name.strip(),
                "date_of_birth": dob,
            }
            if phone:
                payload["phone"] = normalize_phone_number(phone)
            if email:
                payload["email"] = email.lower().strip()

            # Generate idempotency key based on org + location + name + dob + phone/email
            idem_source = f"{organization_id}:{location_id}:{full_name.lower().strip()}:{dob}"
            if phone:
                idem_source += f":{normalize_phone_number(phone)}"
            idempotency_key = hashlib.sha256(idem_source.encode()).hexdigest()[:32]

            async with httpx.AsyncClient(follow_redirects=True, timeout=API_TIMEOUT_SECONDS) as client:
                headers = {
                    "Content-Type": "application/json",
                    "Idempotency-Key": idempotency_key,
                }
                if api_key:
                    headers["X-API-Key"] = api_key
                if ctx["call_id"]:
                    headers["X-Call-ID"] = ctx["call_id"]

                response = await client.post(
                    f"{backend_url}/patients/agent",
                    json=payload,
                    headers=headers,
                )

                duration_ms = (time.time() - start_time) * 1000
                self.metrics.record_api_call("patients/agent", duration_ms, response.status_code in (200, 201))

                if response.status_code in (200, 201):
                    data = response.json()
                    patient = data.get("patient", data)
                    logger.info(
                        f"patient_created_api | patient_id={patient.get('patient_id')} | "
                        f"latency_ms={duration_ms:.0f} | agent_id={ctx['agent_id']} | call_id={ctx['call_id']}"
                    )
                    return True, "OK", patient
                elif response.status_code == 409:
                    # Conflict - patient may already exist
                    return False, "duplicate_patient", None
                else:
                    logger.warning(
                        f"patient_create_api_error | status={response.status_code} | "
                        f"body={response.text[:200]} | agent_id={ctx['agent_id']}"
                    )
                    return False, response.text[:200], None

        except Exception as e:
            ctx = self._log_context()
            logger.error(f"patient_create_exception | error={str(e)[:100]} | agent_id={ctx['agent_id']}")
            return False, str(e), None

    @async_retry(max_retries=2, exceptions=(Exception,))
    async def update_patient_via_api(
        self,
        patient_id: str,
        full_name: Optional[str] = None,
        phone: Optional[str] = None,
        email: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """
        Update patient details via backend API.
        Returns tuple: (success, message)
        """
        import time
        start_time = time.time()
        
        backend_url = os.getenv("BACKEND_URL", "http://localhost:8000")
        api_key = os.getenv("AGENT_API_KEY")

        if backend_url.startswith("http://") and "ngrok" in backend_url:
            backend_url = backend_url.replace("http://", "https://", 1)

        try:
            organization_id = self._ensure_organization_id()
            location_id = self._ensure_location_id()
            ctx = self._log_context()

            payload = {
                "organization_id": organization_id,
                "location_id": location_id,
                "patient_id": patient_id,
            }
            if full_name:
                payload["full_name"] = full_name.strip()
            if phone:
                payload["phone"] = normalize_phone_number(phone)
            if email:
                payload["email"] = email.lower().strip()

            async with httpx.AsyncClient(follow_redirects=True, timeout=API_TIMEOUT_SECONDS) as client:
                headers = {"Content-Type": "application/json"}
                if api_key:
                    headers["X-API-Key"] = api_key
                if ctx["call_id"]:
                    headers["X-Call-ID"] = ctx["call_id"]

                response = await client.patch(
                    f"{backend_url}/patients/agent/{patient_id}",
                    json=payload,
                    headers=headers,
                )

                duration_ms = (time.time() - start_time) * 1000
                self.metrics.record_api_call("patients/agent/update", duration_ms, response.status_code == 200)

                if response.status_code == 200:
                    logger.info(
                        f"patient_updated_api | patient_id={patient_id} | "
                        f"latency_ms={duration_ms:.0f} | agent_id={ctx['agent_id']}"
                    )
                    return True, "OK"
                else:
                    logger.warning(
                        f"patient_update_api_error | status={response.status_code} | "
                        f"agent_id={ctx['agent_id']}"
                    )
                    return False, response.text[:200]

        except Exception as e:
            ctx = self._log_context()
            logger.error(f"patient_update_exception | error={str(e)[:100]} | agent_id={ctx['agent_id']}")
            return False, str(e)

    # =========================================================================
    # Provider API methods (no direct Supabase access)
    # =========================================================================

    @async_retry(max_retries=2, exceptions=(Exception,))
    async def get_providers_via_api(
        self,
        service_type_id: Optional[str] = None,
    ) -> list:
        """
        Get providers for this organization via backend API.
        Optionally filter by service_type_id.
        Returns list of provider dicts.
        """
        import time
        start_time = time.time()
        
        backend_url = os.getenv("BACKEND_URL", "http://localhost:8000")
        api_key = os.getenv("AGENT_API_KEY")

        if backend_url.startswith("http://") and "ngrok" in backend_url:
            backend_url = backend_url.replace("http://", "https://", 1)

        try:
            organization_id = self._ensure_organization_id()
            location_id = self._ensure_location_id()
            ctx = self._log_context()

            params = {
                "organization_id": organization_id,
                "location_id": location_id
            }
            if service_type_id:
                params["service_type_id"] = service_type_id

            async with httpx.AsyncClient(follow_redirects=True, timeout=API_TIMEOUT_SECONDS) as client:
                headers = {"Content-Type": "application/json"}
                if api_key:
                    headers["X-API-Key"] = api_key

                response = await client.get(
                    f"{backend_url}/providers/agent",
                    params=params,
                    headers=headers,
                )

                duration_ms = (time.time() - start_time) * 1000
                self.metrics.record_api_call("providers/agent", duration_ms, response.status_code == 200)

                if response.status_code == 200:
                    data = response.json()
                    # Handle both array and wrapped response
                    providers = data if isinstance(data, list) else data.get("providers", data)
                    logger.info(
                        f"providers_loaded | count={len(providers)} | latency_ms={duration_ms:.0f} | "
                        f"agent_id={ctx['agent_id']}"
                    )
                    return providers
                else:
                    logger.warning(
                        f"providers_api_error | status={response.status_code} | agent_id={ctx['agent_id']}"
                    )
                    return []

        except Exception as e:
            ctx = self._log_context()
            logger.error(f"providers_exception | error={str(e)[:100]} | agent_id={ctx['agent_id']}")
            return []

    async def lookup_service_type_by_name(self, name: str) -> Optional[Dict]:
        """
        Look up a service type by name for this organization via backend API.
        Returns service type dict with service_type_id, name, duration_minutes, etc.
        Returns None if not found.
        """
        try:
            # Fetch all service types and find match locally
            service_types = await self.get_all_service_types()
            
            if not service_types:
                return None
            
            name_lower = name.lower().strip()
            
            # Try exact case-insensitive match first
            for st in service_types:
                if st.get("name", "").lower() == name_lower:
                    return st
            
            # Try partial match if exact match fails
            for st in service_types:
                if name_lower in st.get("name", "").lower():
                    return st
            
            return None
            
        except Exception as e:
            ctx = self._log_context()
            logger.error(
                f"service_type_lookup_error | name={name} | error={str(e)[:100]} | "
                f"agent_id={ctx['agent_id']} | call_id={ctx['call_id']}"
            )
            return None

    async def get_all_service_types(self) -> list:
        """
        Get all active service types for this organization via backend API.
        Returns list of service type dicts.
        """
        import time
        start_time = time.time()
        
        backend_url = os.getenv("BACKEND_URL", "http://localhost:8000")
        api_key = os.getenv("AGENT_API_KEY")

        if backend_url.startswith("http://") and "ngrok" in backend_url:
            backend_url = backend_url.replace("http://", "https://", 1)

        try:
            organization_id = self._ensure_organization_id()
            location_id = self._ensure_location_id()
            ctx = self._log_context()

            async with httpx.AsyncClient(follow_redirects=True, timeout=API_TIMEOUT_SECONDS) as client:
                headers = {"Content-Type": "application/json"}
                if api_key:
                    headers["X-API-Key"] = api_key

                response = await client.get(
                    f"{backend_url}/service-types/agent",
                    params={
                        "organization_id": organization_id,
                        "location_id": location_id
                    },
                    headers=headers,
                )

                duration_ms = (time.time() - start_time) * 1000
                self.metrics.record_api_call("service-types/agent", duration_ms, response.status_code == 200)

                if response.status_code == 200:
                    data = response.json()
                    # Handle both array response and wrapped response
                    service_types = data if isinstance(data, list) else data.get("service_types", data)
                    logger.info(
                        f"service_types_loaded | count={len(service_types)} | latency_ms={duration_ms:.0f} | "
                        f"agent_id={ctx['agent_id']}"
                    )
                    return service_types
                else:
                    logger.warning(
                        f"service_types_api_error | status={response.status_code} | "
                        f"agent_id={ctx['agent_id']}"
                    )
                    return []
            
        except Exception as e:
            ctx = self._log_context()
            logger.error(f"service_types_exception | error={str(e)[:100]} | agent_id={ctx['agent_id']}")
            return []

    @async_retry(max_retries=2, exceptions=(Exception,))
    async def find_available_slots(
        self, 
        date_str: str, 
        service_type: str, 
        provider_id: Optional[str] = None,
        time_of_day: Optional[str] = None,
        min_time: Optional[str] = None,
        max_time: Optional[str] = None
    ) -> str:
        """
        Find available appointment slots using the backend API.
        
        IMPORTANT: service_type is REQUIRED. The backend uses the service duration
        to calculate proper availability (e.g., a 1-hour service won't be offered
        if there's an appointment 30 minutes into the slot).
        """
        import time
        start_time = time.time()
        ctx = self._log_context()
        
        # Validate service_type is provided (required for duration-aware availability)
        if not service_type or not service_type.strip():
            return "I need to know what type of appointment you're looking for. What service do you need?"
        
        try:
            organization_id = self._ensure_organization_id()
            location_id = self._ensure_location_id()
            backend_url = os.getenv("BACKEND_URL", "http://localhost:8000")
            api_key = os.getenv("AGENT_API_KEY")

            # Auto-convert HTTP to HTTPS for ngrok URLs
            if backend_url.startswith("http://") and "ngrok" in backend_url:
                backend_url = backend_url.replace("http://", "https://", 1)

            # Prepare request payload - service_type is required
            payload = {
                "organization_id": organization_id,
                "location_id": location_id,
                "specific_date": date_str,
                "service_type": service_type,  # REQUIRED for duration-aware availability
                "limit": 10,
            }

            # Add optional filters
            if provider_id:
                payload["provider_id"] = provider_id
            if time_of_day:
                payload["time_of_day"] = time_of_day
            if min_time:
                payload["min_time"] = min_time
            if max_time:
                payload["max_time"] = max_time

            # Call backend API with timeout
            async with httpx.AsyncClient(follow_redirects=True, timeout=API_TIMEOUT_SECONDS) as client:
                headers = {"Content-Type": "application/json"}
                if api_key:
                    headers["X-API-Key"] = api_key
                # Add correlation ID for request tracing
                if self._call_id:
                    headers["X-Call-ID"] = self._call_id

                response = await client.post(
                    f"{backend_url}/providers/agent/available-slots",
                    json=payload,
                    headers=headers,
                )
                
                # Record metrics
                duration_ms = (time.time() - start_time) * 1000
                self.metrics.record_api_call("available-slots", duration_ms, response.status_code == 200)
                
                logger.info(
                    f"availability_check | date={date_str} | service={service_type} | "
                    f"status={response.status_code} | latency_ms={duration_ms:.0f} | "
                    f"agent_id={ctx['agent_id']} | call_id={ctx['call_id']}"
                )

                if response.status_code == 200:
                    result = response.json()
                    slots = result.get("slots", [])
                    
                    if not slots:
                        formatted_date = format_date_for_speech(date_str)
                        return f"I don't see any openings for {service_type} on {formatted_date}. Would you like to try a different day?"

                    # Format slots for natural speech (limit to 5)
                    formatted_slots = [format_time_for_speech(slot.get("slot_time", "")) for slot in slots[:5]]
                    
                    if formatted_slots:
                        slots_text = ", ".join(formatted_slots)
                        formatted_date = format_date_for_speech(date_str)
                        return f"On {formatted_date}, we have openings at {slots_text}. Which time works best for you?"
                    else:
                        return result.get("message", "I found some available slots. Which time would you prefer?")

                elif response.status_code == 422:
                    logger.warning(
                        f"availability_validation_error | status=422 | error={response.text[:100]} | "
                        f"agent_id={ctx['agent_id']} | call_id={ctx['call_id']}"
                    )
                    return "I didn't quite catch that. Could you tell me the date and type of appointment you're looking for?"
                else:
                    logger.error(
                        f"availability_api_error | status={response.status_code} | error={response.text[:100]} | "
                        f"agent_id={ctx['agent_id']} | call_id={ctx['call_id']}"
                    )
                    return "I'm having trouble checking our schedule right now. Would you like me to transfer you to someone who can help?"

        except httpx.TimeoutException:
            duration_ms = (time.time() - start_time) * 1000
            self.metrics.record_api_call("available-slots", duration_ms, success=False)
            logger.error(
                f"availability_timeout | latency_ms={duration_ms:.0f} | "
                f"agent_id={ctx['agent_id']} | call_id={ctx['call_id']}"
            )
            return "I'm having trouble connecting to our scheduling system. Please try again in a moment, or I can transfer you."
        except Exception as e:
            duration_ms = (time.time() - start_time) * 1000
            self.metrics.record_api_call("available-slots", duration_ms, success=False)
            logger.error(
                f"availability_exception | error={str(e)[:100]} | "
                f"agent_id={ctx['agent_id']} | call_id={ctx['call_id']}"
            )
            return "I'm having technical difficulties checking availability. Would you like me to transfer you to the front desk?"

    def _generate_idempotency_key(
        self,
        patient_id: str,
        provider_id: str,
        appointment_date: str,
        appointment_time: str,
        service_type_id: str,
    ) -> str:
        """
        Generate idempotency key to prevent duplicate bookings on retry.
        Hash of (org_id, patient_id, provider_id, date, time, service_type_id, call_id)
        """
        import hashlib
        org_id = self.organization_id or ""
        call_id = self._call_id or ""
        key_data = f"{org_id}:{patient_id}:{provider_id}:{appointment_date}:{appointment_time}:{service_type_id}:{call_id}"
        return hashlib.sha256(key_data.encode()).hexdigest()[:32]

    def _log_context(self) -> Dict[str, str]:
        """Return standard context for structured logging."""
        return {
            "agent_id": self.agent_id,
            "organization_id": self.organization_id or "",
            "location_id": self.location_id or "",
            "call_id": self._call_id or "",
        }

    @async_retry(max_retries=2, exceptions=(Exception,))
    async def create_appointment_via_api(
        self,
        patient_id: str,
        provider_id: str,
        appointment_date: str,
        appointment_time: str,
        service_type_id: str,
        send_sms: bool = True,
        send_email: bool = True,
    ) -> Tuple[bool, str, Optional[Dict]]:
        """
        Create appointment via backend API.
        Backend handles: appointment creation, provider schedule blocking, SMS/email notifications.
        
        Uses internal organization_id and agent_id for consistency.
        Generates idempotency key to prevent duplicate bookings on retry.
        
        Returns:
            Tuple of (success, error_message, api_response_data)
        """
        import time
        start_time = time.time()

        # Use internal organization_id and location_id (prevents drift/mismatches)
        organization_id = self._ensure_organization_id()
        location_id = self._ensure_location_id()
        ctx = self._log_context()

        backend_url = os.getenv("BACKEND_URL", "http://localhost:8000")
        api_key = os.getenv("AGENT_API_KEY")

        # Auto-convert HTTP to HTTPS for ngrok URLs
        if backend_url.startswith("http://") and "ngrok" in backend_url:
            backend_url = backend_url.replace("http://", "https://", 1)

        # Generate idempotency key to prevent duplicate bookings on retry
        idempotency_key = self._generate_idempotency_key(
            patient_id, provider_id, appointment_date, appointment_time, service_type_id
        )

        payload = {
            "organization_id": organization_id,
            "location_id": location_id,
            "patient_id": patient_id,
            "provider_id": provider_id,
            "appointment_date": appointment_date,
            "appointment_time": appointment_time,
            "service_type_id": service_type_id,
            "agent_id": self.agent_id,
            "send_sms": send_sms,
            "send_email": send_email,
        }
        # Add call_id if available (links appointment to call)
        if self._call_id:
            payload["call_id"] = self._call_id

        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=API_TIMEOUT_SECONDS) as client:
                headers = {
                    "Content-Type": "application/json",
                    "Idempotency-Key": idempotency_key,
                }
                if api_key:
                    headers["X-API-Key"] = api_key

                resp = await client.post(
                    f"{backend_url}/appointments/agent",
                    json=payload,
                    headers=headers,
                )

                duration_ms = (time.time() - start_time) * 1000
                self.metrics.record_api_call("appointments/agent", duration_ms, resp.status_code in (200, 201))

                if resp.status_code in (200, 201):
                    data = resp.json()
                    appt_id = data.get('appointment', {}).get('appointment_id')
                    logger.info(
                        f"appointment_created | appt_id={appt_id} | latency_ms={duration_ms:.0f} | "
                        f"agent_id={ctx['agent_id']} | org_id={ctx['organization_id']} | call_id={ctx['call_id']}"
                    )
                    return True, "OK", data

                # Handle specific error codes with structured logging
                if resp.status_code == 409:
                    logger.warning(
                        f"appointment_conflict | status=409 | agent_id={ctx['agent_id']} | "
                        f"org_id={ctx['organization_id']} | call_id={ctx['call_id']}"
                    )
                    return False, "slot_already_booked", None

                if resp.status_code == 401:
                    logger.error(
                        f"appointment_auth_error | status=401 | agent_id={ctx['agent_id']} | "
                        f"org_id={ctx['organization_id']}"
                    )
                    return False, "invalid_api_key", None

                if resp.status_code == 422:
                    # Validation error - extract details for user-friendly message
                    error_body = resp.text[:300] if hasattr(resp, 'text') else "Validation error"
                    logger.warning(
                        f"appointment_validation_error | status=422 | error={error_body[:100]} | "
                        f"agent_id={ctx['agent_id']} | call_id={ctx['call_id']}"
                    )
                    # Parse common validation errors
                    if "service" in error_body.lower():
                        return False, "invalid_service", None
                    if "time" in error_body.lower() or "date" in error_body.lower():
                        return False, "invalid_datetime", None
                    if "patient" in error_body.lower():
                        return False, "invalid_patient", None
                    if "provider" in error_body.lower():
                        return False, "invalid_provider", None
                    return False, "validation_error", None

                if resp.status_code == 400:
                    error_body = resp.text[:200] if hasattr(resp, 'text') else "Bad request"
                    logger.warning(
                        f"appointment_bad_request | status=400 | error={error_body[:100]} | "
                        f"agent_id={ctx['agent_id']} | call_id={ctx['call_id']}"
                    )
                    return False, "bad_request", None

                logger.error(
                    f"appointment_unexpected_error | status={resp.status_code} | "
                    f"agent_id={ctx['agent_id']} | call_id={ctx['call_id']}"
                )
                return False, "unexpected_error", None

        except httpx.TimeoutException:
            duration_ms = (time.time() - start_time) * 1000
            self.metrics.record_api_call("appointments/agent", duration_ms, success=False)
            logger.error(
                f"appointment_timeout | latency_ms={duration_ms:.0f} | "
                f"agent_id={ctx['agent_id']} | call_id={ctx['call_id']}"
            )
            return False, "timeout", None
        except Exception as e:
            logger.error(
                f"appointment_exception | error={str(e)[:100]} | "
                f"agent_id={ctx['agent_id']} | call_id={ctx['call_id']}"
            )
            return False, f"exception: {str(e)}", None

    # NOTE: No @async_retry here - create_appointment_via_api() has its own retry logic
    # Retrying at this level would cause "retry squared" behavior and duplicate patient writes
    async def create_appointment(
        self, patient_info: Dict[str, str], time_slot: str, caller_phone: Optional[str] = None
    ) -> Tuple[bool, str]:
        try:
            # Parse time_slot - LLM should send "YYYY-MM-DD HH:MM:SS"
            try:
                # Split by space: "2026-01-15 14:30:00" → ["2026-01-15", "14:30:00"]
                parts = time_slot.strip().split()
                
                if len(parts) == 2:
                    # Format: "YYYY-MM-DD HH:MM:SS"
                    appointment_date_str = parts[0]
                    appointment_time_str = parts[1]
                    
                    # Validate date format
                    try:
                        datetime.strptime(appointment_date_str, "%Y-%m-%d")
                    except ValueError:
                        logger.error(f"Invalid date format in time_slot: '{appointment_date_str}'")
                        return (
                            False, 
                            f"TOOL ERROR: Invalid date format '{appointment_date_str}'. "
                            "time_slot must be 'YYYY-MM-DD HH:MM:SS' (e.g., '2026-01-22 09:00:00'). "
                            "Combine the appointment date with the time."
                        )
                    
                    # Validate time format (accept HH:MM:SS or HH:MM)
                    if len(appointment_time_str.split(':')) == 2:
                        appointment_time_str = f"{appointment_time_str}:00"
                    try:
                        datetime.strptime(appointment_time_str, "%H:%M:%S")
                    except ValueError:
                        logger.error(f"Invalid time format in time_slot: '{appointment_time_str}'")
                        return (
                            False,
                            f"TOOL ERROR: Invalid time format '{appointment_time_str}'. "
                            "Use HH:MM:SS format (e.g., '09:00:00' for 9 AM, '14:00:00' for 2 PM)."
                        )
                    
                elif len(parts) == 1:
                    # Only one part - check if it's just time (contains : but doesn't look like a date)
                    if ':' in parts[0] and not parts[0].startswith(('19', '20')):
                        logger.error(f"Time-only input received for time_slot: '{time_slot}'")
                        return (
                            False,
                            f"TOOL ERROR: Received only time '{time_slot}' without date. "
                            "time_slot MUST be 'YYYY-MM-DD HH:MM:SS'. "
                            "Example: '2026-01-22 09:00:00' for January 22nd, 2026 at 9 AM. "
                            "Combine the confirmed date with the time before calling book_appointment."
                        )
                    else:
                        # Fallback: try the old parsing method for backward compatibility
                        org_timezone = self.organization_timezone or "UTC"
                        appointment_date_str, appointment_time_str = parse_time_slot(
                            time_slot, 
                            timezone=org_timezone
                        )
                else:
                    # More than 2 parts - might be a natural language date
                    org_timezone = self.organization_timezone or "UTC"
                    appointment_date_str, appointment_time_str = parse_time_slot(
                        time_slot, 
                        timezone=org_timezone
                    )
                    
            except ValueError as e:
                error_msg = str(e)
                logger.error(f"Failed to parse time_slot '{time_slot}': {error_msg}")
                if "date" in error_msg.lower() or "could not extract date" in error_msg.lower():
                    return (
                        False, 
                        f"TOOL ERROR: Could not parse date from '{time_slot}'. "
                        "time_slot must be 'YYYY-MM-DD HH:MM:SS' (e.g., '2026-01-22 09:00:00'). "
                        "Include both the date and time."
                    )
                return (
                    False, 
                    f"TOOL ERROR: Could not parse time_slot '{time_slot}': {error_msg}. "
                    "Use format 'YYYY-MM-DD HH:MM:SS'."
                )

            try:
                dob = datetime.strptime(patient_info["dob"], "%Y-%m-%d").date()
            except (KeyError, ValueError):
                try:
                    dob = date_parser.parse(patient_info["dob"], fuzzy=True).date()
                except Exception:
                    return (
                        False,
                        "I didn't catch the date of birth. Could you say it like 'October 21st, 1997'?",
                    )

            full_name = patient_info.get("name", "").strip()
            if not full_name:
                return (False, "I need your full name to complete the booking. What's your name?")

            ctx = self._log_context()

            # Get phone and email from patient_info (may be provided by agent after asking)
            phone_raw = patient_info.get("phone", "").strip() or caller_phone
            email = patient_info.get("email", "").strip().lower() if patient_info.get("email") else ""
            
            # Normalize phone number (add +1 if missing US country code)
            phone = normalize_phone_number(phone_raw) if phone_raw else None

            # Patient lookup via backend API with safe priority order:
            # API handles: phone → email → name+DOB priority matching
            patient_id = None
            existing_patient = None

            # Priority 1: Phone match (normalized)
            if phone:
                lookup_result = await self.lookup_patient_via_api(phone=phone)
                if lookup_result.get("found") and not lookup_result.get("multiple"):
                    existing_patient = lookup_result.get("patient")
                    patient_id = existing_patient.get("patient_id") if existing_patient else None
                    if patient_id:
                        logger.info(
                            f"patient_found_by_phone | patient_id={patient_id} | "
                            f"agent_id={ctx['agent_id']} | call_id={ctx['call_id']}"
                        )

            # Priority 2: Email match (if no phone match)
            if not patient_id and email:
                lookup_result = await self.lookup_patient_via_api(email=email)
                if lookup_result.get("found") and not lookup_result.get("multiple"):
                    existing_patient = lookup_result.get("patient")
                    patient_id = existing_patient.get("patient_id") if existing_patient else None
                    if patient_id:
                        logger.info(
                            f"patient_found_by_email | patient_id={patient_id} | "
                            f"agent_id={ctx['agent_id']} | call_id={ctx['call_id']}"
                        )

            # Priority 3: Name + DOB match (fallback)
            if not patient_id:
                lookup_result = await self.lookup_patient_via_api(name=full_name, dob=dob.isoformat())
                if lookup_result.get("found") and not lookup_result.get("multiple"):
                    existing_patient = lookup_result.get("patient")
                    patient_id = existing_patient.get("patient_id") if existing_patient else None
                    if patient_id:
                        logger.info(
                            f"patient_found_by_name_dob | patient_id={patient_id} | "
                            f"agent_id={ctx['agent_id']} | call_id={ctx['call_id']}"
                        )

            if existing_patient and patient_id:
                # Update phone/email if provided and different (via API)
                update_needed = False
                update_full_name = None
                update_phone = None
                update_email = None
                
                if phone and phone != existing_patient.get("phone"):
                    update_phone = phone
                    update_needed = True
                if email and email.lower() != (existing_patient.get("email") or "").lower():
                    update_email = email
                    update_needed = True
                # Update name if it's more complete (e.g., "Sarah" → "Sarah Johnson")
                if full_name and len(full_name) > len(existing_patient.get("full_name", "")):
                    update_full_name = full_name
                    update_needed = True
                
                if update_needed:
                    await self.update_patient_via_api(
                        patient_id=patient_id,
                        full_name=update_full_name,
                        phone=update_phone,
                        email=update_email,
                    )
            else:
                # Create new patient via backend API
                success, msg, patient_data = await self.create_patient_via_api(
                    full_name=full_name,
                    dob=dob.isoformat(),
                    phone=phone,
                    email=email,
                )
                if not success:
                    if msg == "duplicate_patient":
                        # Race condition - try lookup again
                        lookup_result = await self.lookup_patient_via_api(phone=phone, email=email, name=full_name, dob=dob.isoformat())
                        if lookup_result.get("found"):
                            patient_data = lookup_result.get("patient")
                            patient_id = patient_data.get("patient_id") if patient_data else None
                        if not patient_id:
                            return (False, "There was an issue finding your patient record. Please try again.")
                    else:
                        return (False, "Failed to create patient record. Please try again.")
                else:
                    patient_id = patient_data.get("patient_id") if patient_data else None
                
                if not patient_id:
                    return (False, "Failed to create patient record. Please try again.")
                    
                logger.info(
                    f"patient_created | patient_id={patient_id} | "
                    f"agent_id={ctx['agent_id']} | call_id={ctx['call_id']}"
                )

            # Get service type details (ID, duration, constraints)
            service_type_pref = patient_info.get("service_type", "general")
            provider_id_pref = patient_info.get("provider_id")
            provider_id = None
            
            # Look up service type to get ID and duration (via API)
            service_type_data = await self.lookup_service_type_by_name(service_type_pref)
            if not service_type_data:
                return (False, f"I'm sorry, we don't offer {service_type_pref} appointments. Would you like to hear what services we provide?")
            
            service_type_id = service_type_data["service_type_id"]
            service_type_name = service_type_data.get("name", service_type_pref)
            # Note: duration_minutes is handled by the backend when creating the appointment
            
            # Check min_notice_hours constraint if applicable
            min_notice = service_type_data.get("min_notice_hours", 0)
            if min_notice and min_notice > 0:
                org_timezone = self.organization_timezone or "UTC"
                tz = ZoneInfo(org_timezone)
                
                # Get current time in organization's timezone
                now_local = datetime.now(tz)
                
                # Parse appointment datetime (input is assumed to be in org's local time)
                # Create timezone-aware datetime properly by parsing then localizing
                appointment_naive = datetime.strptime(
                    f"{appointment_date_str} {appointment_time_str}", 
                    "%Y-%m-%d %H:%M:%S"
                )
                # Localize the naive datetime to the org's timezone
                # This treats the input as local time (which is correct for user input)
                appointment_local = appointment_naive.replace(tzinfo=tz)
                
                # Calculate hours until appointment (both datetimes are now tz-aware)
                time_until = appointment_local - now_local
                hours_until = time_until.total_seconds() / 3600
                
                if hours_until < min_notice:
                    logger.info(
                        f"min_notice_rejected | hours_until={hours_until:.1f} | min_notice={min_notice} | "
                        f"agent_id={ctx['agent_id']} | call_id={ctx['call_id']}"
                    )
                    return (False, f"This service requires at least {min_notice} hours advance notice. Please choose a later time or a different day.")
            
            # Get providers via backend API
            providers = await self.get_providers_via_api(service_type_id=service_type_id)
            
            if provider_id_pref:
                # Verify provider exists and offers the service
                for p in providers:
                    if p.get("provider_id") == provider_id_pref:
                        provider_id = provider_id_pref
                        break
            
            if not provider_id:
                # Use first available provider offering the service
                if not providers:
                    return (False, f"No providers available for {service_type_name}. Please contact the office directly.")
                provider_id = providers[0].get("provider_id")

            # Create appointment via backend API
            # Backend handles: appointment creation, provider schedule blocking, SMS/email notifications
            # Note: organization_id, agent_id, and call_id are fetched internally for consistency
            success, err_code, api_result = await self.create_appointment_via_api(
                patient_id=patient_id,
                provider_id=provider_id,
                appointment_date=appointment_date_str,
                appointment_time=appointment_time_str,
                service_type_id=service_type_id,
                send_sms=True,
                send_email=True,
            )

            if not success:
                # Map standardized error codes to user-friendly messages
                error_messages = {
                    "slot_already_booked": "I apologize, that time slot was just taken. Please choose another time.",
                    "invalid_api_key": "I'm having trouble with our booking system. Would you like me to transfer you to the front desk?",
                    "timeout": "Our booking system is taking a bit longer than usual. Would you like to try again, or should I transfer you?",
                    "invalid_service": "That service isn't available. Would you like to hear what services we offer?",
                    "invalid_datetime": "There's an issue with that date or time. Could you confirm when you'd like to come in?",
                    "invalid_patient": "I couldn't find your patient record. Could you confirm your name and date of birth?",
                    "invalid_provider": "That provider isn't available for this service. Would you like me to find another available provider?",
                    "validation_error": "I'm missing some information. Could you confirm your details again?",
                    "bad_request": "Something went wrong with the booking. Would you like to try again?",
                }
                user_message = error_messages.get(
                    err_code, 
                    "I'm sorry — I couldn't complete the booking right now. Would you like to try another time, or should I transfer you?"
                )
                return (False, user_message)

            logger.info(
                f"Successfully created appointment for {full_name} on {appointment_date_str} at {appointment_time_str}"
            )

            # Format confirmation message using API response
            # appointment data available in api_result["appointment"] if needed for logging
            notifications = (api_result or {}).get("notifications", {})

            # Check notification status
            sms_info = notifications.get("sms", {})
            email_info = notifications.get("email", {})
            sms_sent = sms_info.get("sent", False) and sms_info.get("success", False)
            email_sent = email_info.get("sent", False) and email_info.get("success", False)

            # Build notification status note (keep it natural for voice)
            notify_note = ""
            if not sms_sent and not email_sent:
                notify_note = " I wasn't able to send a confirmation message, but your appointment is booked."
            elif sms_sent and not email_sent:
                notify_note = " I've sent you a text confirmation."
            elif not sms_sent and email_sent:
                notify_note = " I've sent you an email confirmation."
            else:
                notify_note = " I've sent you a text and email confirmation."

            formatted_date = datetime.strptime(appointment_date_str, "%Y-%m-%d").strftime(
                "%A, %B %d"
            )
            formatted_time = datetime.strptime(appointment_time_str, "%H:%M:%S").strftime(
                "%I:%M %p"
            ).lstrip("0")

            return (
                True,
                f"You're all set! Your appointment is confirmed for {formatted_date} at {formatted_time}.{notify_note} Is there anything else I can help you with?",
            )

        except Exception as e:
            ctx = self._log_context()
            logger.error(
                f"create_appointment_exception | error={str(e)[:100]} | "
                f"agent_id={ctx['agent_id']} | org_id={ctx['organization_id']} | call_id={ctx['call_id']}"
            )
            return (
                False,
                "I'm sorry, I encountered an error while booking your appointment. Please try again or call the office directly.",
            )

    async def lookup_policy(self, topic: str) -> str:
        """Search knowledge base for policy/FAQ information via backend API."""
        import time
        start_time = time.time()
        
        backend_url = os.getenv("BACKEND_URL", "http://localhost:8000")
        api_key = os.getenv("AGENT_API_KEY")

        if backend_url.startswith("http://") and "ngrok" in backend_url:
            backend_url = backend_url.replace("http://", "https://", 1)

        try:
            organization_id = self._ensure_organization_id()
            location_id = self._ensure_location_id()
            ctx = self._log_context()

            payload = {
                "organization_id": organization_id,
                "location_id": location_id,
                "query": topic,
                "limit": 5,
            }

            async with httpx.AsyncClient(follow_redirects=True, timeout=API_TIMEOUT_SECONDS) as client:
                headers = {"Content-Type": "application/json"}
                if api_key:
                    headers["X-API-Key"] = api_key

                response = await client.post(
                    f"{backend_url}/knowledge-base/agent/search",
                    json=payload,
                    headers=headers,
                )

                duration_ms = (time.time() - start_time) * 1000
                self.metrics.record_api_call("knowledge-base/agent/search", duration_ms, response.status_code == 200)

                if response.status_code == 200:
                    data = response.json()
                    results = data.get("results", [])
                    
                    logger.info(
                        f"knowledge_search | topic={topic[:50]} | results={len(results)} | "
                        f"latency_ms={duration_ms:.0f} | agent_id={ctx['agent_id']}"
                    )

                    if not results:
                        return "I don't have specific information about that topic. Would you like to speak with a staff member who can help?"

                    # Return the most relevant result
                    best_match = results[0]
                    return best_match.get("content", "No content available.")
                else:
                    logger.warning(
                        f"knowledge_search_api_error | status={response.status_code} | "
                        f"agent_id={ctx['agent_id']}"
                    )
                    return "I'm having trouble looking up that information right now. Would you like to speak with a staff member?"

        except Exception as e:
            ctx = self._log_context()
            logger.error(f"knowledge_search_exception | error={str(e)[:100]} | agent_id={ctx['agent_id']}")
            return "I'm sorry, I encountered an error while looking up that information. Please try again or contact the office directly."

    async def get_providers(self, service_type: Optional[str] = None) -> str:
        """
        Get list of providers and their services via backend API.
        If service_type is provided, filter providers that offer that service.
        """
        try:
            ctx = self._log_context()

            # Look up service type ID if filtering
            service_type_id = None
            if service_type:
                service_type_data = await self.lookup_service_type_by_name(service_type)
                if service_type_data:
                    service_type_id = service_type_data["service_type_id"]
                else:
                    return f"I'm sorry, we don't offer {service_type} at this time. Would you like to hear what services we do offer?"

            # Get providers via backend API
            providers_data = await self.get_providers_via_api(service_type_id=service_type_id)
            
            if not providers_data:
                if service_type:
                    return f"I'm sorry, we don't have any providers offering {service_type} at this time."
                return "I'm sorry, we don't have any providers available at this time."
            
            # Fetch all service types for this organization to map IDs to names
            all_service_types = await self.get_all_service_types()
            service_types_map = {st["service_type_id"]: st for st in all_service_types}
            
            providers_list = []
            all_services = set()
            
            for provider in providers_data:
                name = provider.get("name", "Unknown")
                working_hours = provider.get("working_hours", {})
                
                # Map service_type_ids to service names
                service_type_ids = provider.get("service_type_ids", [])
                services = []
                for st_id in service_type_ids:
                    if st_id in service_types_map:
                        services.append(service_types_map[st_id]["name"])
                
                if services:
                    all_services.update(services)
                
                # Format working hours for voice-friendly output
                hours_text = "available during regular business hours"
                if working_hours:
                    days_with_hours = []
                    for day, schedule in working_hours.items():
                        if schedule and isinstance(schedule, dict):
                            start = schedule.get("start", "")
                            end = schedule.get("end", "")
                            if start and end:
                                days_with_hours.append(f"{day} from {start} to {end}")
                    if days_with_hours:
                        hours_text = ", ".join(days_with_hours[:3])  # Limit to first 3 days
                
                services_text = ", ".join(services) if services else "general services"
                providers_list.append(f"{name} offers {services_text}, {hours_text}")
            
            # Build voice-friendly response
            if len(providers_list) == 1:
                result = f"We have one provider: {providers_list[0]}"
            else:
                result = f"We have {len(providers_list)} providers. "
                result += " ".join(providers_list)
            
            # Add combined services list if requested
            if all_services and not service_type:
                services_list = ", ".join(sorted(all_services))
                result += f" Our services include {services_list}."
            
            return result

        except Exception as e:
            ctx = self._log_context()
            logger.error(f"get_providers_exception | error={str(e)[:100]} | agent_id={ctx['agent_id']}")
            return "I'm sorry, I'm having trouble accessing provider information right now. Please try again in a moment."

    async def lookup_patient(
        self, 
        name: Optional[str] = None,
        phone: Optional[str] = None,
        email: Optional[str] = None,
        dob: Optional[str] = None
    ) -> str:
        """
        Look up a patient by name, phone, email, or date of birth via backend API.
        Uses organization_id for scoping. Returns patient info if found.
        """
        try:
            ctx = self._log_context()
            
            # Parse DOB if provided
            dob_iso = None
            if dob:
                try:
                    dob_date = datetime.strptime(dob, "%Y-%m-%d").date()
                    dob_iso = dob_date.isoformat()
                except ValueError:
                    try:
                        dob_date = date_parser.parse(dob, fuzzy=True).date()
                        dob_iso = dob_date.isoformat()
                    except Exception:
                        pass
            
            # Call backend API for patient lookup
            lookup_result = await self.lookup_patient_via_api(
                phone=phone,
                email=email,
                name=name,
                dob=dob_iso,
            )
            
            if not lookup_result.get("found"):
                return "I couldn't find a patient record matching that information. Would you like to create a new patient record?"
            
            if lookup_result.get("multiple"):
                count = lookup_result.get("count", 0)
                message = lookup_result.get("message", "")
                return message if message else f"I found {count} patients matching that information. Could you provide more details to narrow it down, such as your full name and date of birth?"
            
            # Single match found
            patient = lookup_result.get("patient", {})
            patient_name = patient.get("full_name", "Unknown")
            dob_str = patient.get("date_of_birth", "")
            phone_str = patient.get("phone", "")
            email_str = patient.get("email", "")
            
            result = f"I found your patient record. Name: {patient_name}"
            if dob_str:
                try:
                    dob_date = datetime.fromisoformat(dob_str).date() if isinstance(dob_str, str) else dob_str
                    formatted_dob = dob_date.strftime("%B %d, %Y")
                    result += f", date of birth: {formatted_dob}"
                except Exception:
                    pass
            if phone_str:
                result += f", phone: {phone_str}"
            if email_str:
                result += f", email: {email_str}"
            
            return result

        except Exception as e:
            ctx = self._log_context()
            logger.error(f"lookup_patient_exception | error={str(e)[:100]} | agent_id={ctx['agent_id']}")
            return "I'm sorry, I'm having trouble looking up patient information right now. Please try again in a moment."

    async def lookup_appointments(
        self,
        patient_id: Optional[str] = None,
        name: Optional[str] = None,
        phone: Optional[str] = None,
        include_past: bool = False
    ) -> str:
        """
        Look up appointments for a patient via backend API.
        Can search by patient_id, name, or phone.
        By default, only returns future/current appointments.
        """
        import time
        start_time = time.time()
        
        backend_url = os.getenv("BACKEND_URL", "http://localhost:8000")
        api_key = os.getenv("AGENT_API_KEY")

        if backend_url.startswith("http://") and "ngrok" in backend_url:
            backend_url = backend_url.replace("http://", "https://", 1)

        try:
            organization_id = self._ensure_organization_id()
            location_id = self._ensure_location_id()
            ctx = self._log_context()

            payload = {
                "organization_id": organization_id,
                "location_id": location_id,
                "include_past": include_past,
                "limit": 10,
            }
            if patient_id:
                payload["patient_id"] = patient_id
            if phone:
                payload["phone"] = normalize_phone_number(phone)
            if name:
                payload["name"] = name

            async with httpx.AsyncClient(follow_redirects=True, timeout=API_TIMEOUT_SECONDS) as client:
                headers = {"Content-Type": "application/json"}
                if api_key:
                    headers["X-API-Key"] = api_key

                response = await client.post(
                    f"{backend_url}/appointments/agent/lookup",
                    json=payload,
                    headers=headers,
                )

            duration_ms = (time.time() - start_time) * 1000
            self.metrics.record_api_call("appointments/agent/lookup", duration_ms, response.status_code == 200)

            if response.status_code == 200:
                data = response.json()
                appointments = data.get("appointments", [])
                
                logger.info(
                    f"appointments_lookup | count={len(appointments)} | latency_ms={duration_ms:.0f} | "
                    f"agent_id={ctx['agent_id']} | call_id={ctx['call_id']}"
                )

                if not appointments:
                    return "You don't have any upcoming scheduled appointments."

                # Format appointments for voice-friendly output
                appointments_list = []
                appointment_details = []
                for apt in appointments:
                    apt_id = apt.get("appointment_id", "")
                    apt_date = apt.get("appointment_date", "")
                    apt_time = apt.get("appointment_time", "")
                    service = apt.get("service_type", "general")
                    provider_name = apt.get("provider_name", "a provider")

                    try:
                        date_obj = datetime.fromisoformat(apt_date).date() if isinstance(apt_date, str) else apt_date
                        formatted_date = date_obj.strftime("%A, %B %d")

                        time_obj = datetime.strptime(apt_time, "%H:%M:%S").time() if isinstance(apt_time, str) else apt_time
                        formatted_time = time_obj.strftime("%I:%M %p").lstrip("0")

                        appointment_text = f"{formatted_date} at {formatted_time} with {provider_name} for {service}"
                        appointments_list.append(appointment_text)
                        appointment_details.append({
                            "id": apt_id,
                            "text": appointment_text,
                            "date": formatted_date,
                            "time": formatted_time
                        })
                    except Exception:
                        appointment_text = f"{apt_date} at {apt_time} with {provider_name} for {service}"
                        appointments_list.append(appointment_text)
                        appointment_details.append({
                            "id": apt_id,
                            "text": appointment_text,
                            "date": apt_date,
                            "time": apt_time
                        })

                # Build response with appointment IDs for cancellation
                if len(appointments_list) == 1:
                    result = f"You have one appointment scheduled: {appointments_list[0]}"
                    result += f" The appointment ID is {appointment_details[0]['id']}."
                else:
                    result = f"You have {len(appointments_list)} appointments scheduled. "
                    for i, detail in enumerate(appointment_details, 1):
                        result += f"Appointment {i} is {detail['text']} with ID {detail['id']}. "

                return result
            else:
                logger.warning(
                    f"appointments_lookup_api_error | status={response.status_code} | "
                    f"agent_id={ctx['agent_id']}"
                )
                return "I'm sorry, I'm having trouble looking up your appointments right now. Please try again in a moment."

        except Exception as e:
            ctx = self._log_context()
            logger.error(f"appointments_lookup_exception | error={str(e)[:100]} | agent_id={ctx['agent_id']}")
            return "I'm sorry, I'm having trouble looking up your appointments right now. Please try again in a moment."

    async def cancel_appointment(
        self,
        appointment_id: str,
        patient_id: Optional[str] = None,
        name: Optional[str] = None,
        phone: Optional[str] = None,
        reason: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """
        Cancel an appointment via backend API. Requires appointment_id.
        Optionally verify patient identity with patient_id, name, or phone.
        """
        import time
        start_time = time.time()
        
        backend_url = os.getenv("BACKEND_URL", "http://localhost:8000")
        api_key = os.getenv("AGENT_API_KEY")

        if backend_url.startswith("http://") and "ngrok" in backend_url:
            backend_url = backend_url.replace("http://", "https://", 1)

        try:
            organization_id = self._ensure_organization_id()
            location_id = self._ensure_location_id()
            ctx = self._log_context()

            payload = {
                "organization_id": organization_id,
                "location_id": location_id,
                "appointment_id": appointment_id,
            }
            if patient_id:
                payload["patient_id"] = patient_id
            if phone:
                payload["phone"] = normalize_phone_number(phone)
            if name:
                payload["name"] = name
            if reason:
                payload["reason"] = reason[:500]  # Max 500 chars

            async with httpx.AsyncClient(follow_redirects=True, timeout=API_TIMEOUT_SECONDS) as client:
                headers = {"Content-Type": "application/json"}
                if api_key:
                    headers["X-API-Key"] = api_key
                if ctx["call_id"]:
                    headers["X-Call-ID"] = ctx["call_id"]

                response = await client.post(
                    f"{backend_url}/appointments/agent/cancel",
                    json=payload,
                    headers=headers,
                )

                duration_ms = (time.time() - start_time) * 1000
                self.metrics.record_api_call("appointments/agent/cancel", duration_ms, response.status_code == 200)

                if response.status_code == 200:
                    data = response.json()
                    
                    logger.info(
                        f"appointment_cancel | success={data.get('success')} | "
                        f"apt_id={appointment_id} | latency_ms={duration_ms:.0f} | "
                        f"agent_id={ctx['agent_id']} | call_id={ctx['call_id']}"
                    )
                    
                    if data.get("success"):
                        # Format confirmation message
                        cancelled_date = data.get("cancelled_date", "")
                        cancelled_time = data.get("cancelled_time", "")

                        try:
                            date_obj = datetime.fromisoformat(cancelled_date).date() if isinstance(cancelled_date, str) else cancelled_date
                            formatted_date = date_obj.strftime("%A, %B %d")

                            time_obj = datetime.strptime(cancelled_time, "%H:%M:%S").time() if isinstance(cancelled_time, str) else cancelled_time
                            formatted_time = time_obj.strftime("%I:%M %p").lstrip("0")

                            return (True, f"Your appointment for {formatted_date} at {formatted_time} has been cancelled. Is there anything else I can help you with?")
                        except Exception:
                            return (True, "Your appointment has been cancelled. Is there anything else I can help you with?")
                    else:
                        # Handle specific error cases
                        error = data.get("error", "")
                        message = data.get("message", "")
                        
                        if error == "already_cancelled":
                            return (False, "That appointment was already cancelled.")
                        elif error == "verification_failed":
                            return (False, message or "The appointment doesn't match your information. Please verify your details.")
                        elif error == "not_found":
                            return (False, "I couldn't find that appointment. Please check the appointment details and try again.")
                        else:
                            return (False, message or "Failed to cancel the appointment. Please try again or contact the office directly.")
                else:
                    logger.warning(
                        f"appointment_cancel_api_error | status={response.status_code} | "
                        f"agent_id={ctx['agent_id']}"
                    )
                    return (False, "I'm having trouble cancelling your appointment right now. Please try again or contact the office directly.")
                
        except Exception as e:
            ctx = self._log_context()
            logger.error(f"appointment_cancel_exception | error={str(e)[:100]} | agent_id={ctx['agent_id']}")
            return (False, "I'm sorry, I encountered an error while cancelling your appointment. Please try again or contact the office directly.")


# --- ADMIN INSTRUCTIONS (Applied to all agents) ---
ADMIN_INSTRUCTIONS = """You are a voice AI agent for a dental office. Your PRIMARY GOAL is to book appointments efficiently.

═══ CRITICAL RULES ═══

1. BE CONCISE: Keep responses to 1-2 short sentences. Never use lists or numbered options when speaking.
2. ONE QUESTION AT A TIME: Never ask for multiple pieces of information at once.
3. NEVER RE-ASK: Once you have information, DO NOT ask for it again. Track what you've collected.
4. CONFIRM ONCE: Do ONE final confirmation before booking, not multiple.

═══ STATE TRACKING (Mental Checklist) ═══

Track these fields. Once collected, NEVER re-ask:
□ full_name - Patient's name (confirm unusual spellings once)
□ dob - Date of birth (confirm once when given)
□ phone - "Use this number" or provided number
□ service_type - Type of appointment needed
□ appointment_date - The date they want (YYYY-MM-DD internally)
□ appointment_time - The time slot chosen (HH:MM:SS internally)

═══ SPEECH FORMATTING ═══

- Dates: Say "January 22nd" not "2026-01-22"
- Times: Say "9 AM" not "09:00:00"
- Phone: Only read back digit-by-digit if they give a NEW number
- Names: Spell letter-by-letter only if unusual

═══ ANTI-PATTERNS (Never Do These) ═══

❌ "Can you confirm your date of birth?" (after they already gave it)
❌ "Let me confirm one more time..." (one confirmation is enough)
❌ "Just to confirm, just to confirm..." (repetitive confirmations)
❌ Asking for information you already have
❌ Multiple confirmation rounds before booking

═══ GOOD PATTERNS ═══

✓ Collect info → Move to next step immediately
✓ When ready to book, do ONE summary → Book
✓ If booking fails, fix the issue and retry (don't start over)
✓ Keep moving forward, don't loop back"""

# --- THE INTELLIGENT AGENT ---
class DentalAgent(Agent):
    def __init__(self, office_name: str, base_instructions: str, db: DatabaseHelper):
        # Get current date/time in organization's timezone
        org_timezone = db.organization_timezone or "UTC"
        tz = ZoneInfo(org_timezone)
        now = datetime.now(tz)
        
        # Format for context
        today_formatted = now.strftime("%A, %B %d, %Y")
        current_time = now.strftime("%I:%M %p").lstrip("0")
        
        # Gold-standard dental call workflow with state machine
        enhanced_instructions = f"""{ADMIN_INSTRUCTIONS}

{base_instructions}

TODAY: {today_formatted}, {current_time} ({org_timezone})

═══ BOOKING WORKFLOW ═══

STEP 1: Greet → Ask intent (book/reschedule/cancel/question)

STEP 2: If booking → "Booking for yourself or someone else?"

STEP 3: Collect patient info (ask ONCE per field, mark as ✓ collected):
  □ Name → ✓ (confirm unusual spellings once, then MOVE ON)
  □ DOB → ✓ (confirm once: "November 19th, 2000?", then MOVE ON)  
  □ Phone → ✓ (if "use this number", just say "Got it" and MOVE ON)
  ⚠️ NEVER re-ask for info already collected!

STEP 4: Service type (ALWAYS offer options first):
  - Call get_service_types FIRST to see what's available
  - Then ask: "We offer [service1] and [service2]. Which would you like?"
  - Don't ask open-ended "What type of appointment?" - give them choices

STEP 5: Date & time:
  - Get date preference → check_availability → Offer 2-3 times
  - Patient picks → Store both date AND time

STEP 6: ONE confirmation then book:
  "[Name], [service] on [date] at [time]. Correct?"
  - If yes → book_appointment immediately → Done
  - Do NOT re-confirm, do NOT ask "one more time"

STEP 7: "Anything else?" → If no, end_call

═══ TOOL USAGE ═══

get_service_types:
  - Call BEFORE asking what service they want
  - Then offer the options to the patient

check_availability:
  - Requires: date (YYYY-MM-DD), service_type
  - Optional: time_preference ("morning", "afternoon", "evening")
  - Calculate dates: "tomorrow" = +1 day, "next Thursday" = Thursday 7+ days out

book_appointment:
  - CRITICAL: time_slot MUST be "YYYY-MM-DD HH:MM:SS"
  - Example: Thursday Jan 22 at 9 AM → time_slot = "2026-01-22 09:00:00"
  - Time conversion: 9 AM → 09:00:00, 2 PM → 14:00:00
  - If phone is null, caller's phone is used automatically

═══ DATE/TIME HANDLING ═══

INTERNAL (for tools): "2026-01-22 09:00:00"
SPOKEN (to patient): "Thursday, January 22nd at 9 AM"

═══ CRITICAL RULES ═══

1. NEVER re-ask for name, DOB, or phone once collected.
2. ONE confirmation before booking - not two, not three, ONE.
3. If tool returns error, READ IT - it tells you exactly what's wrong.
4. Keep responses to 1-2 sentences. This is a phone call.
5. When patient confirms, BOOK IMMEDIATELY. Don't re-confirm.
"""
        
        super().__init__(instructions=enhanced_instructions)
        self.db = db
        self.office_name = office_name
        self._caller_phone = None

    @function_tool
    async def check_availability(
        self, 
        ctx: RunContext, 
        date: str, 
        service_type: str,
        time_preference: Optional[str] = None
    ) -> str:
        """
        Check available appointment slots for a specific date and service type.
        
        Args:
            date: MUST be YYYY-MM-DD format (e.g., "2026-01-22"). Calculate dates yourself:
                  - "tomorrow" → add 1 day to today
                  - "next Thursday" → find Thursday that's 7+ days away
            service_type: REQUIRED. Service name (e.g., "Cleaning", "Checkup").
            time_preference: Optional. Use when patient specifies a time preference:
                  - "morning" → returns slots before 12 PM
                  - "afternoon" → returns slots 12 PM - 5 PM
                  - "evening" → returns slots after 5 PM
                  - null → returns all available slots
        
        Returns available time slots in conversational format.
        """
        logger.info(f"Checking availability for {service_type} on {date}, preference={time_preference}")
        
        # Validate date input
        is_valid, error_msg = validate_date_input(date)
        if not is_valid:
            return error_msg
        
        # Validate service_type is provided (REQUIRED)
        if not service_type or not service_type.strip():
            return "I need to know what type of appointment you're looking for. What service do you need?"
        
        # Sanitize inputs
        service_type = sanitize_input(service_type, max_length=50)
        
        # Map time preference to time_of_day parameter
        time_of_day = None
        if time_preference:
            pref_lower = time_preference.lower().strip()
            if pref_lower in ("morning", "am", "early"):
                time_of_day = "morning"
            elif pref_lower in ("afternoon", "pm", "midday"):
                time_of_day = "afternoon"
            elif pref_lower in ("evening", "late", "late afternoon"):
                time_of_day = "evening"
        
        try:
            return await self.db.find_available_slots(date, service_type, time_of_day=time_of_day)
        except Exception as e:
            logger.error(f"Error checking availability: {e}")
            return "I'm having trouble checking availability. Would you like me to transfer you to the front desk?"

    @function_tool
    async def book_appointment(
        self,
        ctx: RunContext,
        full_name: str, 
        dob: str, 
        time_slot: str,
        phone: Optional[str] = None,
        email: Optional[str] = None,
        service_type: Optional[str] = None
    ) -> str:
        """
        Book an appointment. Call this ONCE after confirming details.
        
        CRITICAL - time_slot FORMAT:
        time_slot MUST be "YYYY-MM-DD HH:MM:SS" (date AND time combined).
        
        ✓ CORRECT: "2026-01-22 09:00:00" (January 22nd at 9 AM)
        ✓ CORRECT: "2026-01-22 14:00:00" (January 22nd at 2 PM)
        ✗ WRONG: "09:00:00" (missing date - will fail!)
        ✗ WRONG: "2026-01-22" (missing time - will fail!)
        
        Time conversion: 9 AM → 09:00:00, 2 PM → 14:00:00, 12 PM → 12:00:00
        
        Args:
            full_name: Patient's full name
            dob: Date of birth as YYYY-MM-DD (e.g., "2000-11-19")
            time_slot: MUST be "YYYY-MM-DD HH:MM:SS" - combine date and time!
            phone: Optional. If null/empty, uses caller's phone automatically.
            email: Optional email address
            service_type: Service name (e.g., "Cleaning")
        """
        logger.info(f"Booking: {full_name} @ {time_slot}, phone={phone}, service={service_type}")
        try:
            # Get caller phone as fallback
            caller_phone = getattr(self, '_caller_phone', None)
            
            # Fix phone: if empty or just "+1", use caller_phone
            if not phone or phone.strip() in ["+1", "+", "1", ""]:
                phone = None
            
            patient_info = {
                "name": full_name, 
                "dob": dob,
                "phone": phone or "",
                "email": email or "",
                "service_type": service_type or "general"
            }
            
            # Pass to database - it will handle the parsing
            final_caller_phone = phone or caller_phone
            success, message = await self.db.create_appointment(
                patient_info, 
                time_slot, 
                caller_phone=final_caller_phone
            )
            return message
            
        except Exception as e:
            logger.error(f"Error booking appointment: {e}")
            return "I encountered an error booking your appointment. Please try again or call the office directly."

    @function_tool
    async def lookup_policy(self, ctx: RunContext, topic: str) -> str:
        logger.info(f"Looking up policy: {topic}")
        try:
            return await self.db.lookup_policy(topic)
        except Exception as e:
            logger.error(f"Error looking up policy: {e}")
            return "I'm sorry, I'm having trouble accessing that information right now. Would you like to speak with a staff member?"

    @function_tool
    async def get_providers(self, ctx: RunContext, service_type: Optional[str] = None) -> str:
        """
        Get information about providers and their services.
        
        Use this when:
        - Patient asks about available providers
        - Patient wants to know which providers offer a specific service
        - Patient asks about services offered by the office
        
        Args:
            service_type: Optional. Filter providers by service type (e.g., "cleaning", "orthodontic", "consultation")
        """
        logger.info(f"Getting providers for service_type: {service_type}")
        try:
            return await self.db.get_providers(service_type)
        except Exception as e:
            logger.error(f"Error getting providers: {e}")
            return "I'm sorry, I'm having trouble accessing provider information right now. Please try again in a moment."

    @function_tool
    async def get_service_types(self, ctx: RunContext) -> str:
        """
        Get list of all available service types offered by this dental office.
        
        Use this when:
        - Patient asks "what services do you offer?"
        - Patient is unsure what type of appointment they need
        - You need to suggest appointment types to the patient
        
        Returns a list of services with descriptions and durations.
        """
        logger.info("Getting available service types")
        try:
            service_types = await self.db.get_all_service_types()
            
            if not service_types:
                return "I'm sorry, I don't have information about our services right now. Please contact the office directly."
            
            # Format for voice-friendly output
            services_list = []
            for st in service_types:
                name = st.get("name", "Unknown")
                duration = st.get("duration_minutes", 30)
                description = st.get("description", "")
                
                if description:
                    services_list.append(f"{name} which takes about {duration} minutes: {description}")
                else:
                    services_list.append(f"{name} which takes about {duration} minutes")
            
            if len(services_list) == 1:
                return f"We offer {services_list[0]}."
            else:
                # Voice-friendly list
                services_text = ", ".join(services_list[:-1]) + f", and {services_list[-1]}"
                return f"We offer the following services: {services_text}."
                
        except Exception as e:
            logger.error(f"Error getting service types: {e}")
            return "I'm sorry, I'm having trouble accessing our service information right now."

    @function_tool
    async def lookup_patient(
        self,
        ctx: RunContext,
        name: Optional[str] = None,
        phone: Optional[str] = None,
        email: Optional[str] = None,
        dob: Optional[str] = None
    ) -> str:
        """
        Look up an existing patient in the system.
        
        Use this when:
        - Patient says they are an existing patient
        - You need to verify patient information
        - Patient wants to check their information on file
        
        You can search by any combination of:
        - name: Patient's full name (partial match supported)
        - phone: Phone number
        - email: Email address
        - dob: Date of birth in YYYY-MM-DD format
        
        Provide at least one field. More fields help narrow down the search.
        """
        logger.info(f"Looking up patient: name={name}, phone={phone}, email={email}, dob={dob}")
        try:
            return await self.db.lookup_patient(name=name, phone=phone, email=email, dob=dob)
        except Exception as e:
            logger.error(f"Error looking up patient: {e}")
            return "I'm sorry, I'm having trouble looking up patient information right now. Please try again in a moment."

    @function_tool
    async def lookup_appointments(
        self,
        ctx: RunContext,
        name: Optional[str] = None,
        phone: Optional[str] = None
    ) -> str:
        """
        Look up a patient's scheduled appointments.
        
        Use this when:
        - Patient asks about their appointments
        - Patient wants to check when they have an appointment
        - Patient wants to cancel or reschedule an appointment
        
        Args:
            name: Patient's name (use if patient hasn't been identified yet)
            phone: Patient's phone number (use if patient hasn't been identified yet)
        
        Note: If you've already identified the patient, you can use just name or phone.
        This will return all upcoming scheduled appointments for the patient.
        """
        logger.info(f"Looking up appointments for: name={name}, phone={phone}")
        try:
            return await self.db.lookup_appointments(name=name, phone=phone, include_past=False)
        except Exception as e:
            logger.error(f"Error looking up appointments: {e}")
            return "I'm sorry, I'm having trouble looking up your appointments right now. Please try again in a moment."

    @function_tool
    async def cancel_appointment(
        self,
        ctx: RunContext,
        appointment_id: str,
        name: Optional[str] = None,
        phone: Optional[str] = None
    ) -> str:
        """
        Cancel a scheduled appointment.
        
        IMPORTANT: Before canceling, you MUST:
        1. First use lookup_appointments to find the appointment(s)
        2. If multiple appointments exist, confirm which one the patient wants to cancel
        3. Confirm the date and time with the patient before canceling
        
        Use this when:
        - Patient explicitly requests to cancel an appointment
        - Patient has confirmed the specific appointment they want to cancel
        
        Args:
            appointment_id: The appointment ID from lookup_appointments (required)
            name: Patient's name for verification (optional but recommended)
            phone: Patient's phone number for verification (optional but recommended)
        
        Returns a confirmation message if successful.
        """
        logger.info(f"Canceling appointment: appointment_id={appointment_id}, name={name}, phone={phone}")
        try:
            success, message = await self.db.cancel_appointment(
                appointment_id=appointment_id,
                name=name,
                phone=phone
            )
            return message
        except Exception as e:
            logger.error(f"Error canceling appointment: {e}")
            return "I'm sorry, I encountered an error while canceling your appointment. Please try again or contact the office directly."

    @function_tool
    async def end_call(self, ctx: RunContext) -> str:
        """
        End the call when the conversation has naturally concluded.
        Use this when:
        - The user's request has been fully resolved
        - The user has indicated they're done (e.g., says "thank you", "goodbye", "that's all")
        - The appointment has been successfully booked and confirmed
        - There's nothing more to discuss and the conversation has reached a natural conclusion
        
        This tool should NOT be used if:
        - The user is still asking questions
        - The appointment booking is incomplete
        - There are unresolved issues
        
        The tool will say a goodbye message and then end the call.
        """
        logger.info("End call tool invoked - conversation concluded")
        
        try:
            # Say a polite goodbye message and wait for it to complete
            # Using say() which returns a SpeechHandle that can be awaited
            goodbye_handle = await self.session.say(
                "Thank you for calling. Have a great day!",
                allow_interruptions=False,
            )
            # Wait for the goodbye message to finish playing
            await goodbye_handle
            
            # End the call by deleting the room
            job_ctx = get_job_context()
            await job_ctx.api.room.delete_room(
                api.DeleteRoomRequest(room=job_ctx.room.name)
            )
            
            return "Call ended successfully"
            
        except Exception as e:
            logger.error(f"Error ending call: {e}")
            # Try to end the call anyway
            try:
                job_ctx = get_job_context()
                await job_ctx.api.room.delete_room(
                    api.DeleteRoomRequest(room=job_ctx.room.name)
                )
            except Exception as cleanup_error:
                logger.error(f"Error during call cleanup: {cleanup_error}")
            return "Call ending"

    @function_tool
    async def transfer_call(self, ctx: RunContext, reason: Optional[str] = None) -> str:
        """
        Transfer the call to the office staff immediately.

        IMPORTANT - When to use this tool:
        - Customer explicitly asks to speak with a human/staff member
        - Complex billing or insurance questions that require account access
        - Medical emergencies or urgent concerns
        - Technical issues you cannot resolve
        - After multiple failed attempts to help the customer

        DO NOT use this tool if:
        - You can resolve the issue using available tools (check_availability, book_appointment, etc.)
        - The customer just needs information you can provide

        CRITICAL: Once you call this tool, the transfer happens IMMEDIATELY.
        Say a brief goodbye message BEFORE calling this tool, not after.

        Args:
            reason: Reason for the transfer (for logging)
        """
        logger.info(f"🔄 TRANSFER INITIATED - Reason: {reason or 'Customer request'}")
        print(f"[CONSOLE] 🔄 Call transfer starting - Reason: {reason or 'Customer request'}")

        try:
            # Get transfer number from database
            transfer_number = self.db.get_transfer_number()

            if not transfer_number:
                logger.error("❌ No transfer number configured for this organization")
                print("[CONSOLE] ❌ ERROR: No transfer number configured")
                return "ERROR: Transfer number not configured. Please ask the customer to call back or provide a direct number."

            # Normalize transfer number format (ensure it starts with tel:)
            if not transfer_number.startswith("tel:"):
                # Add tel: prefix if not present
                transfer_number = f"tel:{transfer_number}" if transfer_number.startswith("+") else f"tel:+{transfer_number.lstrip('+')}"

            logger.info(f"✅ Transfer number validated: {transfer_number}")
            print(f"[CONSOLE] ✅ Transfer number: {transfer_number}")
            
            # Get job context to access API (needed for SIP transfer)
            job_ctx = get_job_context()
            room_name = job_ctx.room.name

            # Find the SIP participant (non-agent participant) in the room
            logger.info(f"🔍 Looking for SIP participant in room: {room_name}")
            participants_response = await job_ctx.api.room.list_participants(
                api.ListParticipantsRequest(room=room_name)
            )

            logger.info(f"📋 Found {len(participants_response.participants)} participants in room")
            sip_participant_identity = None

            for participant in participants_response.participants:
                logger.info(f"   Participant: {participant.identity} | Kind: {participant.kind if hasattr(participant, 'kind') else 'N/A'}")

                # Skip agent participants (identity usually starts with "agent")
                if participant.identity and participant.identity.startswith("agent"):
                    logger.info(f"   ↳ Skipping agent participant: {participant.identity}")
                    continue

                # Found a non-agent participant - this is our SIP caller
                sip_participant_identity = participant.identity
                logger.info(f"   ✅ Found SIP participant: {sip_participant_identity}")
                break

            if not sip_participant_identity:
                logger.error("❌ Could not find SIP participant in room for transfer")
                print("[CONSOLE] ❌ ERROR: No SIP participant found for transfer")
                return "ERROR: Could not find caller participant for transfer. Transfer aborted."

            logger.info(f"🚀 Executing SIP transfer: {sip_participant_identity} → {transfer_number}")
            print(f"[CONSOLE] 🚀 Transferring {sip_participant_identity} to {transfer_number}")
            
            # Create transfer request
            transfer_request = TransferSIPParticipantRequest(
                room_name=room_name,
                participant_identity=sip_participant_identity,
                transfer_to=transfer_number,
                play_dialtone=False,  # Don't play dialtone during transfer
            )

            # Execute the transfer using SIP API
            logger.info("⏳ Executing SIP REFER transfer...")
            await job_ctx.api.sip.transfer_sip_participant(transfer_request)

            # Transfer initiated successfully
            logger.info(f"✅ SUCCESS - SIP REFER transfer initiated to {transfer_number}")
            print(f"[CONSOLE] ✅ SUCCESS - Call transferred to {transfer_number}")

            # Return immediately - the transfer is now in progress
            # DO NOT generate additional responses or say anything
            return "TRANSFER_COMPLETE"

        except Exception as e:
            logger.error(f"❌ TRANSFER FAILED: {e}", exc_info=True)
            print(f"[CONSOLE] ❌ TRANSFER ERROR: {str(e)}")

            # Check if it's a SIP-specific error with metadata
            if hasattr(e, 'metadata') and e.metadata:
                sip_status_code = e.metadata.get('sip_status_code', '')
                sip_status = e.metadata.get('sip_status', '')
                logger.error(f"   SIP Error Code: {sip_status_code}, Status: {sip_status}")
                print(f"[CONSOLE]    SIP Code: {sip_status_code}, Status: {sip_status}")

            return f"ERROR: Transfer failed - {str(e)}. Please try calling the office directly."


# --- SERVER & SESSION SETUP ---
server = AgentServer()


@server.rtc_session(agent_name="inbound-dental-agent")
async def entrypoint(ctx: JobContext):
    """
    Main entry point for every incoming call / web session.

    OPTIMIZED FOR FAST CALL PICKUP:
    - Critical operations (agent config) are awaited immediately
    - Non-critical operations (metadata update, backend notification) run in background
    - This ensures the agent answers calls quickly without blocking on non-essential tasks
    """
    # Capture call start timestamp IMMEDIATELY (before any async operations)
    call_started_at = datetime.now(timezone.utc).isoformat()
    start_time = datetime.now(timezone.utc)  # For measuring pickup time
    logger.info("🔔 ENTRYPOINT invoked (incoming call received)")
    await ctx.connect()
    
    # Prefer job metadata (agent dispatch) + fallback to room metadata
    agent_id = "default_office"
    organization_id = None  # Can be provided from dispatch metadata to speed up queries
    called_number = None  # Dental office number (phone_number in dispatch rule)
    job_metadata_dict = {}

    try:
        if ctx.job and ctx.job.metadata:
            job_metadata_dict = json.loads(ctx.job.metadata)
            agent_id = job_metadata_dict.get("agent_id", agent_id)
            organization_id = job_metadata_dict.get("organization_id")  # Get from dispatch metadata
            called_number = job_metadata_dict.get("phone_number") or job_metadata_dict.get("calledNumber")  # Get from dispatch metadata
    except Exception as e:
        logger.warning(f"Failed to parse job metadata: {e}")

    if agent_id == "default_office":
        try:
            room_md = json.loads(ctx.room.metadata) if ctx.room.metadata else {}
            agent_id = room_md.get("agent_id", agent_id)
            if not organization_id:
                organization_id = room_md.get("organization_id")
            if not called_number:
                called_number = room_md.get("phone_number") or room_md.get("calledNumber")
        except Exception as e:
            logger.warning(f"Failed to parse room metadata: {e}")
        
    logger.info(f"Starting session for Agent ID: {agent_id}, Organization ID: {organization_id}, Called Number: {called_number}")

    # Get the caller's phone number (the number the patient is calling from)
    # This will be used for patient record creation/updates
    caller_phone = None
    
    # If called_number not in metadata, try to get it from SIP participant attributes (fallback)
    if not called_number:
        try:
            # List participants in the room to find the SIP participant
            participants_response = await ctx.api.room.list_participants(
                api.ListParticipantsRequest(room=ctx.room.name)
            )
            
            # Find the SIP participant (non-agent participant)
            for participant in participants_response.participants:
                # Skip agent participants
                if participant.identity and participant.identity.startswith("agent"):
                    continue
                    
                # SIP participants have attributes that include both caller and called numbers
                # The caller number is the patient's phone number
                # The called number is the dental office number
                if hasattr(participant, 'attributes') and participant.attributes:
                    # Get caller's phone number (patient's number)
                    if not caller_phone:
                        caller_phone = (
                            participant.attributes.get("from") or
                            participant.attributes.get("caller-id") or
                            participant.attributes.get("caller") or
                            participant.attributes.get("callerNumber") or
                            participant.attributes.get("caller-number")
                        )
                        if caller_phone:
                            logger.info(f"Found caller phone number from participant attributes: {caller_phone}")
                            print(f"[CONSOLE] Caller phone number: {caller_phone}")
                    
                    # Check for called number in attributes (dental office number)
                    # Common attribute keys: "called-number", "to", "callee", "calledNumber"
                    if not called_number:
                        called_number = (
                            participant.attributes.get("called-number") or
                            participant.attributes.get("to") or
                            participant.attributes.get("callee") or
                            participant.attributes.get("calledNumber")
                        )
                        if called_number:
                            logger.info(f"Found called number (dental office number) from participant attributes: {called_number}")
                            print(f"[CONSOLE] Called number (dental office): {called_number}")
                    
                    # If we found both, we can break
                    if caller_phone and called_number:
                        break
                
                # Also check participant metadata if attributes don't have it
                if (not caller_phone or not called_number) and hasattr(participant, 'metadata') and participant.metadata:
                    try:
                        metadata = json.loads(participant.metadata) if participant.metadata else {}
                        
                        if not caller_phone:
                            caller_phone = (
                                metadata.get("from") or
                                metadata.get("caller-id") or
                                metadata.get("caller") or
                                metadata.get("callerNumber") or
                                metadata.get("caller-number")
                            )
                            if caller_phone:
                                logger.info(f"Found caller phone number in participant metadata: {caller_phone}")
                                print(f"[CONSOLE] Caller phone number: {caller_phone}")
                        
                        if not called_number:
                            called_number = (
                                metadata.get("called-number") or
                                metadata.get("to") or
                                metadata.get("callee") or
                                metadata.get("calledNumber")
                            )
                            if called_number:
                                logger.info(f"Found called number in participant metadata: {called_number}")
                                print(f"[CONSOLE] Called number (dental office): {called_number}")
                    except Exception:
                        pass
            
            if not called_number:
                logger.warning("Could not determine called number (dental office number) from participants")
            else:
                logger.info(f"Dental office number that was called: {called_number}")
                print(f"[CONSOLE] Called number (dental office): {called_number}")
                
        except Exception as e:
            logger.warning(f"Failed to get phone numbers from participants: {e}")
            # Continue - don't fail the call if we can't get the numbers
    
    # Final fallback: Try to extract caller phone from room name if still not found
    if not caller_phone:
        caller_phone = extract_phone_from_room_name(ctx.room.name)
        if caller_phone:
            logger.info(f"Found caller phone number from room name (fallback): {caller_phone}")
            print(f"[CONSOLE] Caller phone number (from room name fallback): {caller_phone}")

    # Initialize DatabaseHelper with organization_id if available (speeds up queries)
    db = DatabaseHelper(agent_id=agent_id, organization_id=organization_id)

    # CRITICAL: Get agent config first (needed for agent instructions)
    try:
        config = await db.get_agent_config()
    except Exception as e:
        logger.error(f"Failed to fetch agent config: {e}")
        return

    # Background task: Update room metadata (non-blocking)
    async def update_room_metadata_background():
        """Update room metadata in the background to avoid delaying call pickup"""
        try:
            # Prepare room metadata by merging job metadata with organization info
            room_metadata_dict = {
                "agent_id": agent_id,
                "organization_id": db.organization_id,
                "call_started_at": call_started_at,  # Use timestamp captured at entrypoint start
                "room_name": ctx.room.name,
            }

            # Add called number if available (dental office number that was dialed)
            if called_number:
                room_metadata_dict["called_number"] = called_number

            # Copy all fields from job metadata to room metadata
            if job_metadata_dict:
                room_metadata_dict.update(job_metadata_dict)

            # Update room metadata via API
            await ctx.api.room.update_room_metadata(
                api.UpdateRoomMetadataRequest(
                    room=ctx.room.name,
                    metadata=json.dumps(room_metadata_dict)
                )
            )
            logger.info("✅ Room metadata updated (background)")
            print("[CONSOLE] ✅ Room metadata updated")

        except Exception as e:
            logger.error(f"❌ Failed to update room metadata: {e}")
            print(f"[CONSOLE] ERROR: Failed to update room metadata: {e}")

    # Background task: Notify backend about call creation (non-blocking)
    async def notify_backend_call_creation():
        """Notify backend about call creation in the background"""
        import hashlib
        
        backend_url = os.getenv("BACKEND_URL", "http://localhost:8000")
        api_key = os.getenv("AGENT_API_KEY")

        # Auto-convert HTTP to HTTPS for ngrok URLs
        if backend_url.startswith("http://") and "ngrok" in backend_url:
            backend_url = backend_url.replace("http://", "https://", 1)

        # Generate idempotency key to prevent duplicate call records on retry
        idempotency_data = f"{agent_id}:{db.organization_id}:{ctx.room.name}"
        idempotency_key = hashlib.sha256(idempotency_data.encode()).hexdigest()[:32]

        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=10.0) as client:
                headers = {
                    "Content-Type": "application/json",
                    "Idempotency-Key": idempotency_key,
                }
                if api_key:
                    headers["X-API-Key"] = api_key

                # Prepare request payload
                request_payload = {
                    "agent_id": agent_id,
                    "organization_id": db.organization_id,
                    "location_id": db.location_id,
                    "call_started_at": call_started_at,  # Use timestamp captured at entrypoint start
                    "room_name": ctx.room.name,
                    "to_phone": called_number,
                }

                if called_number:
                    request_payload["called_number"] = called_number
                if caller_phone:
                    request_payload["from_phone"] = caller_phone

                response = await client.post(
                    f"{backend_url}/calls/agent",
                    json=request_payload,
                    headers=headers,
                )
                if response.status_code in (200, 201):
                    result = response.json()
                    call_id = result.get('call_id')
                    # Store call_id on db helper for use in appointment creation
                    if call_id:
                        db._call_id = call_id
                        logger.info(
                            f"call_created | call_id={call_id} | room={ctx.room.name} | "
                            f"agent_id={agent_id} | org_id={db.organization_id}"
                        )
                        print(f"[CONSOLE] ✅ Call record: {call_id}")
                    else:
                        logger.warning(
                            f"call_created_no_id | room={ctx.room.name} | agent_id={agent_id}"
                        )
                        print("[CONSOLE] ⚠️ Call record created but no call_id returned")
                else:
                    # Improved error logging for debugging
                    error_body = response.text[:200] if hasattr(response, 'text') else "N/A"
                    logger.warning(
                        f"call_create_failed | status={response.status_code} | "
                        f"room={ctx.room.name} | agent_id={agent_id} | error={error_body[:100]}"
                    )
        except Exception as e:
            logger.error(
                f"call_create_exception | error={str(e)[:100]} | "
                f"room={ctx.room.name} | agent_id={agent_id}"
            )

    # Start background tasks (non-blocking - don't await)
    asyncio.create_task(update_room_metadata_background())
    asyncio.create_task(notify_backend_call_creation())

    agent = DentalAgent(
        office_name=config["office_name"],
        base_instructions=config["system_prompt"],
        db=db,
    )
    
    # Set caller phone number on agent so it can be used during appointment booking
    if caller_phone:
        agent._caller_phone = caller_phone
        logger.info(f"Set caller phone number on agent: {caller_phone}")

    # Configure TTS with validation
    voice_id = config.get("voice_id")
    cartesia_api_key = os.getenv("CARTESIA_API_KEY")
    
    if not cartesia_api_key:
        logger.error(
            "CARTESIA_API_KEY not set in environment variables. "
            "Cartesia TTS will fail. Please set CARTESIA_API_KEY in your .env.local file."
        )
    else:
        logger.info("Cartesia API key found in environment")
    
    # Validate voice_id - use fallback if empty or invalid
    if voice_id:
        voice_id = voice_id.strip() if isinstance(voice_id, str) else None
        if not voice_id:
            logger.warning(f"voice_id from database is empty, using fallback voice: {FALLBACK_VOICE_ID}")
            voice_id = FALLBACK_VOICE_ID
    else:
        logger.info(f"No voice_id provided, using fallback voice: {FALLBACK_VOICE_ID}")
        voice_id = FALLBACK_VOICE_ID
    
    # Initialize Cartesia TTS
    # NOTE: If you see HTTP 402 errors during calls, this indicates "Payment Required":
    # - Your Cartesia account has insufficient credits/quota
    # - Check your Cartesia dashboard for account status and billing
    # - Add credits to your Cartesia account to resolve this issue
    try:
        logger.info(f"Using Cartesia TTS with voice_id: {voice_id}")
        tts_plugin = cartesia.TTS(model="sonic-english", voice=voice_id)
    except Exception as e:
        logger.error(f"Failed to initialize Cartesia TTS with voice_id {voice_id}: {e}")
        # Try fallback voice if the provided voice failed
        if voice_id != FALLBACK_VOICE_ID:
            logger.warning(f"Trying fallback voice: {FALLBACK_VOICE_ID}")
            try:
                tts_plugin = cartesia.TTS(model="sonic-english", voice=FALLBACK_VOICE_ID)
                logger.info("Successfully initialized Cartesia TTS with fallback voice")
            except Exception as fallback_error:
                logger.error(f"Fallback voice also failed: {fallback_error}")
                raise RuntimeError(
                    "Cannot initialize Cartesia TTS. Please check your CARTESIA_API_KEY and Cartesia account status."
                ) from fallback_error
        else:
            raise RuntimeError(
                "Cannot initialize Cartesia TTS with fallback voice. Please check your CARTESIA_API_KEY and Cartesia account status."
            ) from e

    # Create session with preemptive generation for reduced latency
    # Use VAD from prewarm (loaded in background for faster startup)
    # Note: VAD sensitivity is controlled by turn_detection model settings
    session = AgentSession(
        stt=deepgram.STT(model="nova-3-medical"),  # Optimized for medical terminology (dental office)
        llm=openai.LLM(model="gpt-4o"),  # Best model for voice conversations
        tts=tts_plugin,
        vad=ctx.proc.userdata.get("vad") or silero.VAD.load(
            min_speech_duration=0.3,      # Minimum speech to detect (300ms)
            min_silence_duration=0.8,     # CRITICAL: Wait 800ms before assuming user is done (was 0.5s default)
            padding_duration=0.3,         # Add 300ms padding to speech segments
            activation_threshold=0.5,     # Voice detection sensitivity (0.0-1.0)
        ),                                # Use prewarmed VAD if available
        turn_detection=MultilingualModel(),  # Handles turn detection with configurable sensitivity
        preemptive_generation=True,  # Start generating response as soon as final transcript is available
        user_away_timeout=12.0,  # SILENCE HANDLING: Prompt user after 12 seconds of no input
    )

    # Set up background audio with minimal thinking sounds
    # Very subtle keyboard sounds at low volume and low probability
    background_audio = BackgroundAudioPlayer(
        thinking_sound=[
            AudioConfig(BuiltinAudioClip.KEYBOARD_TYPING, volume=0.02, probability=0.08),
            AudioConfig(BuiltinAudioClip.KEYBOARD_TYPING2, volume=0.02, probability=0.04),
        ],
    )

    # SILENCE HANDLER: Prompt user if they go "away" (no input for 12 seconds)
    # This prevents calls from dying silently when STT fails to transcribe
    silence_prompt_count = 0  # Track how many times we've prompted
    MAX_SILENCE_PROMPTS = 3   # Maximum prompts before offering transfer
    
    async def on_user_state_changed_async(ev: UserStateChangedEvent):
        nonlocal silence_prompt_count
        
        if ev.new_state == "away":
            silence_prompt_count += 1
            logger.warning(f"User went away (silence detected) - prompt #{silence_prompt_count}")
            
            if silence_prompt_count >= MAX_SILENCE_PROMPTS:
                # After multiple failed attempts, offer to transfer
                await session.say(
                    "I'm having trouble hearing you. Would you like me to transfer you to someone who can help?",
                    allow_interruptions=True,
                )
            elif silence_prompt_count == 2:
                # Second prompt - slightly more helpful
                await session.say(
                    "I still couldn't hear you. Could you try speaking a bit louder or closer to your phone?",
                    allow_interruptions=True,
                )
            else:
                # First prompt - gentle nudge
                await session.say(
                    "I'm sorry, I didn't catch that. Are you still there?",
                    allow_interruptions=True,
                )
        elif ev.new_state == "speaking":
            # User started speaking again - reset the counter
            silence_prompt_count = 0
    
    def on_user_state_changed(ev: UserStateChangedEvent):
        """Synchronous wrapper for async event handler"""
        asyncio.create_task(on_user_state_changed_async(ev))
    
    session.on("user_state_changed", on_user_state_changed)

    # Collect metrics for observability
    usage_collector = metrics.UsageCollector()

    @session.on("metrics_collected")
    def _on_metrics_collected(ev: MetricsCollectedEvent):
        metrics.log_metrics(ev.metrics)
        usage_collector.collect(ev.metrics)

    async def log_usage():
        # Log LiveKit metrics
        usage_summary = usage_collector.get_summary()
        logger.info(f"Usage summary: {usage_summary}")
        
        # Log database/API metrics
        db_metrics = db.metrics.get_summary()
        logger.info(f"DB/API metrics: {db_metrics}")

    ctx.add_shutdown_callback(log_usage)

    # Transcript capture - store transcripts and send at end of call
    transcript_list = []

    @session.on("conversation_item_added")
    def on_conversation_item_added(ev: ConversationItemAddedEvent):
        """Capture transcripts when added to conversation history"""
        item = ev.item
        
        # Extract transcript data
        speaker = "user" if item.role == "user" else "agent"
        
        # Handle content - it might be a string, list, or other type
        content = item.content if hasattr(item, 'content') else str(item)
        if isinstance(content, list):
            # If content is a list, join it into a string
            text = " ".join(str(c) for c in content)
        else:
            text = str(content)
        
        # Convert created_at timestamp to ISO string
        timestamp = datetime.fromtimestamp(ev.created_at).isoformat()
        
        # PHI protection: Log only metadata, not raw transcript content
        # Raw content is stored in transcript_list for backend submission only
        logger.info(
            f"transcript_turn | speaker={speaker} | chars={len(text)} | "
            f"room={ctx.room.name} | agent_id={agent_id}"
        )
        # Console output for debugging (truncated, development only)
        if os.getenv("DEBUG_TRANSCRIPTS", "false").lower() == "true":
            print(f"[CONSOLE] {speaker.upper()}: {text[:50]}...")
        
        # Add to transcript list
        transcript_list.append({
            "speaker": speaker,
            "text": text,
            "timestamp": timestamp,
            "role": item.role,  # "user" or "assistant"
        })

    async def send_full_transcript_on_shutdown():
        """Send complete transcript to backend when call ends"""
        import hashlib
        
        if not transcript_list:
            logger.info("No transcripts to send")
            return
        
        backend_url = os.getenv("BACKEND_URL", "http://localhost:8000")
        api_key = os.getenv("AGENT_API_KEY")
        
        # Auto-convert HTTP to HTTPS for ngrok URLs
        if backend_url.startswith("http://") and "ngrok" in backend_url:
            backend_url = backend_url.replace("http://", "https://", 1)
        
        call_ended_at = datetime.now().isoformat()
        
        # Generate idempotency key to prevent duplicate transcripts on retry
        # Use call_id (most stable) or fall back to room_name
        # This prevents duplicates even if retries happen across minute boundaries
        idempotency_base = db._call_id if db._call_id else ctx.room.name
        idempotency_data = f"transcript:{idempotency_base}:{agent_id}"
        idempotency_key = hashlib.sha256(idempotency_data.encode()).hexdigest()[:32]
        
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=10.0) as client:
                headers = {
                    "Content-Type": "application/json",
                    "Idempotency-Key": idempotency_key,
                }
                if api_key:
                    headers["X-API-Key"] = api_key
                # Add call_id for correlation if available
                if db._call_id:
                    headers["X-Call-ID"] = db._call_id
                
                response = await client.post(
                    f"{backend_url}/calls/agent/transcript/rough",
                    json={
                        "room_name": ctx.room.name,
                        "agent_id": agent_id,
                        "organization_id": db.organization_id,
                        "location_id": db.location_id,
                        "call_id": db._call_id,  # Include call_id for linking
                        "transcripts": transcript_list,  # Full array of all transcripts
                        "call_ended_at": call_ended_at,
                        "total_turns": len(transcript_list),
                    },
                    headers=headers,
                )
                if response.status_code in (200, 201):
                    logger.info(
                        f"transcript_sent | turns={len(transcript_list)} | room={ctx.room.name} | "
                        f"agent_id={agent_id} | call_id={db._call_id or 'N/A'}"
                    )
                    print(f"[CONSOLE] ✅ Full transcript sent: {len(transcript_list)} turns")
                else:
                    logger.warning(
                        f"transcript_send_failed | status={response.status_code} | "
                        f"room={ctx.room.name} | agent_id={agent_id} | error={response.text[:100]}"
                    )
                    print(f"[CONSOLE] WARNING: Failed to send transcript: {response.status_code}")
        except Exception as e:
            logger.error(
                f"transcript_exception | error={str(e)[:100]} | "
                f"room={ctx.room.name} | agent_id={agent_id} | call_id={db._call_id or 'N/A'}"
            )
            print(f"[CONSOLE] ERROR: Failed to send transcript: {e}")

    ctx.add_shutdown_callback(send_full_transcript_on_shutdown)

    await session.start(
        room=ctx.room,
        agent=agent,
        room_options=room_io.RoomOptions(
            audio_input=room_io.AudioInputOptions(
                noise_cancellation=noise_cancellation.BVC()
            )
        ),
    )

    # Start Egress recording (audio-only for voice calls)
    # The recording will automatically stop when all participants leave the room
    # The webhook is configured in LiveKit dashboard to notify your backend when recording completes
    # 
    # NOTE: Recordings are saved to AWS S3 bucket.
    # Environment variables required:
    # - EGRESS_S3_BUCKET: Your AWS S3 bucket name
    # - AWS_ACCESS_KEY_ID: AWS access key ID
    # - AWS_SECRET_ACCESS_KEY: AWS secret access key
    # - AWS_REGION: AWS region (e.g., us-east-1)
    try:
        # Check if AWS S3 configuration is available
        s3_bucket = os.getenv("EGRESS_S3_BUCKET")
        aws_access_key = os.getenv("AWS_ACCESS_KEY_ID")
        aws_secret_key = os.getenv("AWS_SECRET_ACCESS_KEY")
        aws_region = os.getenv("AWS_REGION", "us-east-1")
        
        # Build the egress request
        if s3_bucket and aws_access_key and aws_secret_key:
            # Create file output with AWS S3 destination
            # For audio-only, use OGG format (best for voice)
            file_output = api.EncodedFileOutput()
            file_output.file_type = api.EncodedFileType.OGG  # Audio-only format (OGG Opus)
            file_output.filepath = f"calls/{agent_id}/{ctx.room.name}.ogg"
            
            # Configure AWS S3 upload (standard S3, no custom endpoint needed)
            s3_upload = api.S3Upload()
            s3_upload.access_key = aws_access_key
            s3_upload.secret = aws_secret_key
            s3_upload.region = aws_region
            s3_upload.bucket = s3_bucket
            # No endpoint needed for standard AWS S3
            file_output.s3.CopyFrom(s3_upload)
            
            egress_request = api.RoomCompositeEgressRequest()
            egress_request.room_name = ctx.room.name
            egress_request.audio_only = True
            egress_request.file_outputs.append(file_output)
        else:
            # Fallback: No S3 config, use default (may fail, but won't break the call)
            logger.warning(
                "EGRESS_S3_BUCKET/AWS credentials not configured. Recording may fail. "
                "Required: EGRESS_S3_BUCKET, AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, AWS_REGION"
            )
            egress_request = api.RoomCompositeEgressRequest(
                room_name=ctx.room.name,
                audio_only=True,
            )
        
        egress_info = await ctx.api.egress.start_room_composite_egress(egress_request)
        logger.info(
            f"Egress recording started: egress_id={egress_info.egress_id}, "
            f"room={ctx.room.name}, agent_id={agent_id}"
        )
        
        # TODO: Store egress_id in your database for tracking
        # This helps reconcile webhook events with call records
        
    except Exception as e:
        logger.error(f"Failed to start egress recording: {e}", exc_info=True)
        # Continue even if recording fails - don't break the call

    # Start background audio player
    await background_audio.start(room=ctx.room, agent_session=session)

    # Use session.say() instead of generate_reply() for predefined first message
    # This is more efficient as it skips LLM processing for a static greeting
    # Normalize the first message for TTS compatibility (convert Unicode characters)
    first_message_normalized = normalize_text_for_tts(config["first_message"])
    await session.say(
        first_message_normalized,
        allow_interruptions=False,  # Don't allow interruption of the greeting
    )

    # Log call pickup time
    pickup_time = (datetime.now(timezone.utc) - start_time).total_seconds()
    logger.info(f"⚡ Call answered in {pickup_time:.2f}s")
    print(f"[CONSOLE] ⚡ Call pickup time: {pickup_time:.2f}s")

    # Cleanup background audio on shutdown
    async def cleanup():
        await background_audio.aclose()

    ctx.add_shutdown_callback(cleanup)


def prewarm(proc: JobProcess):
    proc.userdata["vad"] = silero.VAD.load(
        min_speech_duration=0.3,
        min_silence_duration=1.0,  # CRITICAL for preventing interruptions
        padding_duration=0.3,
        activation_threshold=0.5,
    )


if __name__ == "__main__":
    cli.run_app(
        WorkerOptions(
            entrypoint_fnc=entrypoint,
            prewarm_fnc=prewarm,
            # ✅ REQUIRED when using @server.rtc_session(agent_name="...")
            agent_name="inbound-dental-agent",
        )
        )