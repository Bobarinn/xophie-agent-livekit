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
from supabase import create_client, Client
from openai import OpenAI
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
EMBEDDING_MODEL = "text-embedding-3-small"  # OpenAI embedding model
EMBEDDING_DIMENSIONS = 1536  # Dimensions for text-embedding-3-small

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

# --- LAZY INITIALIZATION ---
_supabase_client: Optional[Client] = None
_openai_client: Optional[OpenAI] = None


def get_supabase_client() -> Client:
    """Get or create the Supabase client (lazy initialization)"""
    global _supabase_client
    if _supabase_client is None:
        SUPABASE_URL = os.getenv("SUPABASE_URL")
        SUPABASE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY")
        if not SUPABASE_URL or not SUPABASE_KEY:
            raise ValueError(
                "SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must be set in environment variables"
            )
        _supabase_client = create_client(SUPABASE_URL, SUPABASE_KEY)
    return _supabase_client


def get_openai_client() -> OpenAI:
    """Get or create the OpenAI client (lazy initialization)"""
    global _openai_client
    if _openai_client is None:
        api_key = os.getenv("OPENAI_API_KEY")
        if not api_key:
            raise ValueError("OPENAI_API_KEY must be set in environment variables")
        _openai_client = OpenAI(api_key=api_key)
    return _openai_client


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
    
    # Convert curly quotes to straight quotes (optional, but safer)
    text = text.replace('"', '"').replace('"', '"')  # Double quotes
    text = text.replace(''', "'").replace(''', "'")  # Single quotes
    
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
    """
    if not time_slot_str or not time_slot_str.strip():
        raise ValueError("Time slot string cannot be empty. Must include both date and time.")
    
    time_slot_str = time_slot_str.strip()
    
    # Pattern to match time (e.g., "12:30 PM", "2:00 AM", "14:30")
    time_pattern = r"(\d{1,2}):(\d{2})\s*(AM|PM)?"
    time_match = re.search(time_pattern, time_slot_str, re.IGNORECASE)

    time_str = None
    if time_match:
        hour = int(time_match.group(1))
        minute = int(time_match.group(2))
        am_pm = time_match.group(3)

        if am_pm:
            am_pm = am_pm.upper()
            if am_pm == "PM" and hour != 12:
                hour += 12
            elif am_pm == "AM" and hour == 12:
                hour = 0

        time_str = f"{hour:02d}:{minute:02d}:00"
        # Remove the time pattern from the string to get the date part
        date_part = re.sub(time_pattern, "", time_slot_str, flags=re.IGNORECASE).strip()
        # Clean up common separators like "at", "on"
        date_part = re.sub(r"\s+(at|on)\s+", " ", date_part, flags=re.IGNORECASE).strip()
    else:
        date_part = time_slot_str

    # If date_part is empty after removing time, raise error
    if not date_part:
        raise ValueError(
            f"Could not extract date from '{time_slot_str}'. "
            "The time slot must include both date and time (e.g., 'January 6, 2026 12:30 PM')."
        )

    # Parse the date part (handles relative dates like "tomorrow", "next Tuesday")
    try:
        date_str = parse_date_string(date_part, timezone=timezone)
    except ValueError as e:
        raise ValueError(
            f"Could not understand the date in '{time_slot_str}'. "
            f"Error: {str(e)}. "
            "Please provide the full date and time together (e.g., 'January 6, 2026 12:30 PM')."
        )

    if not time_str:
        raise ValueError(
            f"Could not extract time from '{time_slot_str}'. "
            "Please include a time like '10:00 AM' along with the date."
        )

    return (date_str, time_str)


# --- DATABASE LAYER ---
class DatabaseHelper:
    """
    Handles all interactions with Supabase. 
    All queries are scoped to a specific organization_id for multi-tenancy.
    Initialized with agent_id (from metadata), which is resolved to organization_id.
    
    Features:
    - Caching for agent config (5-minute TTL)
    - Metrics collection for monitoring
    - Automatic retry with exponential backoff
    """

    def __init__(self, agent_id: str, organization_id: Optional[str] = None):
        self.agent_id = agent_id
        self.organization_id: Optional[str] = organization_id
        self.organization_timezone: Optional[str] = None
        self.organization_transfer_number: Optional[str] = None
        self.client: Optional[Client] = None
        self._initialized = False
        
        # Caching
        self._config_cache: Optional[Dict[str, str]] = None
        self._config_cache_time: Optional[datetime] = None
        
        # Metrics
        self.metrics = MetricsCollector()

    def _ensure_client(self) -> Client:
        if not self._initialized:
            self.client = get_supabase_client()
            self._initialized = True
        if self.client is None:
            raise RuntimeError("Supabase client not available")
        return self.client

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
        
        # Cache miss - fetch from database
        try:
            config = await self._fetch_agent_config_from_db()
            self._config_cache = config
            self._config_cache_time = datetime.now()
            return config
        except Exception as e:
            # If cache exists but expired, return stale cache on error (resilience)
            if self._config_cache:
                logger.warning(f"DB fetch failed, using stale cache: {e}")
                return self._config_cache
            logger.error(f"Error fetching agent config: {e}")
            return self._get_fallback_config()

    @async_retry(max_retries=2, exceptions=(Exception,))
    async def _fetch_agent_config_from_db(self) -> Dict[str, str]:
        """Internal method to fetch agent config from database."""
        try:
            client = self._ensure_client()
            self.metrics.record_db_query()

            # If organization_id was provided, we can skip agent lookup
            if not self.organization_id:
                logger.info(f"Fetching organization_id from agent record for {self.agent_id}")
                response = (
                    client.table("agents")
                    .select("organization_id, system_prompt, first_message, voice_id, agent_name")
                    .eq("agent_id", self.agent_id)
                    .execute()
                )
                if not response.data:
                    logger.warning(f"Agent {self.agent_id} not found in database")
                    return self._get_fallback_config()

                agent_data = response.data[0]
                self.organization_id = agent_data.get("organization_id")
                if not self.organization_id:
                    logger.error(f"Agent {self.agent_id} has no organization_id")
                    return self._get_fallback_config()
                
                agent_system_prompt = agent_data.get("system_prompt", "")
                agent_first_message = agent_data.get("first_message", "")
                agent_voice_id = agent_data.get("voice_id")
                agent_name = agent_data.get("agent_name", "")
            else:
                logger.info(f"Using organization_id from dispatch: {self.organization_id}")
                response = (
                    client.table("agents")
                    .select("system_prompt, first_message, voice_id, agent_name")
                    .eq("agent_id", self.agent_id)
                    .execute()
                )
                if not response.data:
                    logger.warning(f"Agent {self.agent_id} not found in database")
                    return self._get_fallback_config()
                
                agent_data = response.data[0]
                agent_system_prompt = agent_data.get("system_prompt", "")
                agent_first_message = agent_data.get("first_message", "")
                agent_voice_id = agent_data.get("voice_id")
                agent_name = agent_data.get("agent_name", "")

            org_response = (
                client.table("organizations")
                .select("name, timezone, transfer_number")
                .eq("organization_id", self.organization_id)
                .execute()
            )

            organization_name = "Dental Office"
            if org_response.data:
                org_data = org_response.data[0]
                organization_name = org_data.get("name", "Dental Office")
                self.organization_timezone = org_data.get("timezone", "UTC")
                self.organization_transfer_number = org_data.get("transfer_number")
            else:
                self.organization_timezone = "UTC"
                self.organization_transfer_number = None

            return {
                "system_prompt": agent_system_prompt,
                "first_message": agent_first_message,
                "voice_id": agent_voice_id,
                "office_name": organization_name,
                "agent_name": agent_name,
            }

        except Exception as e:
            logger.error(f"Error fetching agent config for {self.agent_id}: {e}")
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
    
    def get_transfer_number(self) -> Optional[str]:
        """Get the transfer number for this organization."""
        return self.organization_transfer_number

    async def lookup_service_type_by_name(self, name: str) -> Optional[Dict]:
        """
        Look up a service type by name for this organization.
        Returns service type dict with service_type_id, name, duration_minutes, etc.
        Returns None if not found.
        """
        try:
            client = self._ensure_client()
            organization_id = self._ensure_organization_id()
            
            # Try exact case-insensitive match first
            response = (
                client.table("service_types")
                .select("service_type_id, name, duration_minutes, is_active, requires_consultation, min_notice_hours, preparation_instructions")
                .eq("organization_id", organization_id)
                .ilike("name", name)
                .eq("is_active", True)
                .limit(1)
                .execute()
            )
            
            if response.data:
                return response.data[0]
            
            # Try partial match if exact match fails
            response = (
                client.table("service_types")
                .select("service_type_id, name, duration_minutes, is_active, requires_consultation, min_notice_hours, preparation_instructions")
                .eq("organization_id", organization_id)
                .ilike("name", f"%{name}%")
                .eq("is_active", True)
                .limit(1)
                .execute()
            )
            
            return response.data[0] if response.data else None
            
        except Exception as e:
            logger.error(f"Error looking up service type '{name}': {e}")
            return None

    async def get_all_service_types(self) -> list:
        """
        Get all active service types for this organization.
        Returns list of service type dicts.
        """
        try:
            client = self._ensure_client()
            organization_id = self._ensure_organization_id()
            
            response = (
                client.table("service_types")
                .select("service_type_id, name, duration_minutes, description, requires_consultation, min_notice_hours, preparation_instructions")
                .eq("organization_id", organization_id)
                .eq("is_active", True)
                .order("display_order", desc=False)
                .execute()
            )
            
            return response.data or []
            
        except Exception as e:
            logger.error(f"Error fetching service types: {e}")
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
        
        # Validate service_type is provided (required for duration-aware availability)
        if not service_type or not service_type.strip():
            return "I need to know what type of appointment you're looking for. What service do you need?"
        
        try:
            organization_id = self._ensure_organization_id()
            backend_url = os.getenv("BACKEND_URL", "http://localhost:8000")
            api_key = os.getenv("AGENT_API_KEY")

            # Auto-convert HTTP to HTTPS for ngrok URLs
            if backend_url.startswith("http://") and "ngrok" in backend_url:
                backend_url = backend_url.replace("http://", "https://", 1)

            # Prepare request payload - service_type is required
            payload = {
                "organization_id": organization_id,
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

                response = await client.post(
                    f"{backend_url}/providers/agent/available-slots",
                    json=payload,
                    headers=headers,
                )
                
                # Record metrics
                duration_ms = (time.time() - start_time) * 1000
                self.metrics.record_api_call("available-slots", duration_ms, response.status_code == 200)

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
                    logger.warning(f"Invalid request to available-slots API: {response.text[:200]}")
                    return "I didn't quite catch that. Could you tell me the date and type of appointment you're looking for?"
                else:
                    logger.error(f"Backend API error {response.status_code}: {response.text[:200]}")
                    return "I'm having trouble checking our schedule right now. Would you like me to transfer you to someone who can help?"

        except httpx.TimeoutException:
            duration_ms = (time.time() - start_time) * 1000
            self.metrics.record_api_call("available-slots", duration_ms, success=False)
            logger.error("Timeout calling available-slots API")
            return "I'm having trouble connecting to our scheduling system. Please try again in a moment, or I can transfer you."
        except Exception as e:
            duration_ms = (time.time() - start_time) * 1000
            self.metrics.record_api_call("available-slots", duration_ms, success=False)
            logger.error(f"Error finding available slots: {e}", exc_info=True)
            return "I'm having technical difficulties checking availability. Would you like me to transfer you to the front desk?"

    @async_retry(max_retries=2, exceptions=(Exception,))
    async def create_appointment(
        self, patient_info: Dict[str, str], time_slot: str, caller_phone: Optional[str] = None
    ) -> Tuple[bool, str]:
        try:
            client = self._ensure_client()

            # Parse time_slot - LLM should send "YYYY-MM-DD HH:MM:SS"
            try:
                # Split by space: "2026-01-15 14:30:00" → ["2026-01-15", "14:30:00"]
                parts = time_slot.strip().split()
                
                if len(parts) == 2:
                    # Format: "YYYY-MM-DD HH:MM:SS"
                    appointment_date_str = parts[0]
                    appointment_time_str = parts[1]
                    
                    # Validate date format
                    datetime.strptime(appointment_date_str, "%Y-%m-%d")
                    
                    # Validate time format (accept HH:MM:SS or HH:MM)
                    if len(appointment_time_str.split(':')) == 2:
                        appointment_time_str = f"{appointment_time_str}:00"
                    datetime.strptime(appointment_time_str, "%H:%M:%S")
                    
                else:
                    # Fallback: try the old parsing method for backward compatibility
                    org_timezone = self.organization_timezone or "UTC"
                    appointment_date_str, appointment_time_str = parse_time_slot(
                        time_slot, 
                        timezone=org_timezone
                    )
                    
            except ValueError:
                return (
                    False, 
                    "I had trouble with the appointment time. Could you confirm the date and time again?"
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

            organization_id = self._ensure_organization_id()

            # Get phone and email from patient_info (may be provided by agent after asking)
            phone_raw = patient_info.get("phone", "").strip() or caller_phone
            email = patient_info.get("email", "").strip()
            
            # Normalize phone number (add +1 if missing US country code)
            phone = normalize_phone_number(phone_raw) if phone_raw else None

            existing_patient_response = (
                client.table("patients")
                .select("patient_id, phone, email")
                .eq("organization_id", organization_id)
                .eq("full_name", full_name)
                .eq("date_of_birth", dob.isoformat())
                .execute()
            )

            if existing_patient_response.data:
                patient_id = existing_patient_response.data[0]["patient_id"]
                # Update phone/email if provided and different
                update_data = {}
                if phone and phone != existing_patient_response.data[0].get("phone"):
                    # Normalize phone number before storing
                    update_data["phone"] = normalize_phone_number(phone) if phone else phone
                if email and email != existing_patient_response.data[0].get("email"):
                    update_data["email"] = email
                
                if update_data:
                    client.table("patients").update(update_data).eq("patient_id", patient_id).execute()
            else:
                # Create new patient with phone/email
                patient_data = {
                    "organization_id": organization_id,
                    "full_name": full_name,
                    "date_of_birth": dob.isoformat(),
                }
                if phone:
                    # Normalize phone number before storing (add +1 if missing US country code)
                    patient_data["phone"] = normalize_phone_number(phone)
                if email:
                    patient_data["email"] = email
                
                new_patient_response = (
                    client.table("patients")
                    .insert(patient_data)
                    .execute()
                )
                if not new_patient_response.data:
                    return (False, "Failed to create patient record. Please try again.")
                patient_id = new_patient_response.data[0]["patient_id"]

            # Get service type details (ID, duration, constraints)
            service_type_pref = patient_info.get("service_type", "general")
            provider_id_pref = patient_info.get("provider_id")
            provider_id = None
            
            # Look up service type to get ID and duration
            service_type_data = await self.lookup_service_type_by_name(service_type_pref)
            if not service_type_data:
                return (False, f"I'm sorry, we don't offer {service_type_pref} appointments. Would you like to hear what services we provide?")
            
            service_type_id = service_type_data["service_type_id"]
            service_type_name = service_type_data.get("name", service_type_pref)
            duration_minutes = service_type_data.get("duration_minutes", DEFAULT_APPOINTMENT_DURATION_MINUTES)
            
            # Check min_notice_hours constraint if applicable
            min_notice = service_type_data.get("min_notice_hours", 0)
            if min_notice and min_notice > 0:
                org_timezone = self.organization_timezone or "UTC"
                tz = ZoneInfo(org_timezone)
                now = datetime.now(tz)
                appointment_datetime_check = datetime.strptime(f"{appointment_date_str} {appointment_time_str}", "%Y-%m-%d %H:%M:%S")
                appointment_datetime_tz = appointment_datetime_check.replace(tzinfo=tz)
                hours_until = (appointment_datetime_tz - now).total_seconds() / 3600
                if hours_until < min_notice:
                    return (False, f"This service requires at least {min_notice} hours advance notice. Please choose a later time or a different day.")
            
            if provider_id_pref:
                # Verify provider exists and offers the service
                provider_check = (
                    client.table("providers")
                    .select("provider_id")
                    .eq("organization_id", organization_id)
                    .eq("provider_id", provider_id_pref)
                    .contains("service_type_ids", [service_type_id])
                    .execute()
                )
                if provider_check.data:
                    provider_id = provider_id_pref
            
            if not provider_id:
                # Find first available provider offering the service
                providers_response = (
                    client.table("providers")
                    .select("provider_id")
                    .eq("organization_id", organization_id)
                    .contains("service_type_ids", [service_type_id])
                    .limit(1)
                    .execute()
                )
                if not providers_response.data:
                    return (False, f"No providers available for {service_type_name}. Please contact the office directly.")
                provider_id = providers_response.data[0]["provider_id"]

            existing_appt_response = (
                client.table("appointments")
                .select("appointment_id")
                .eq("organization_id", organization_id)
                .eq("provider_id", provider_id)
                .eq("appointment_date", appointment_date_str)
                .eq("appointment_time", appointment_time_str)
                .eq("status", "scheduled")
                .execute()
            )
            if existing_appt_response.data:
                return (False, "I apologize, that time slot was just taken. Please choose another time.")

            # The unique constraint on (provider_id, appointment_date, appointment_time)
            # will prevent double-booking if two calls happen simultaneously
            try:
                appointment_response = (
                    client.table("appointments")
                    .insert(
                        {
                            "organization_id": organization_id,
                            "agent_id": self.agent_id,
                            "patient_id": patient_id,
                            "provider_id": provider_id,
                            "appointment_date": appointment_date_str,
                            "appointment_time": appointment_time_str,
                            "service_type_id": service_type_id,
                            "status": "scheduled",
                        }
                    )
                    .execute()
                )
                if not appointment_response.data:
                    return (False, "Failed to create appointment. Please try again.")
            except Exception as insert_error:
                # Check if this is a unique constraint violation (race condition)
                error_str = str(insert_error).lower()
                if "unique" in error_str or "duplicate" in error_str or "constraint" in error_str:
                    logger.warning("Race condition detected: slot was taken between check and insert")
                    return (False, "I apologize, that time slot was just taken by another caller. Please choose another time.")
                # Re-raise if it's a different error
                raise

            logger.info(
                f"Successfully created appointment for {full_name} on {appointment_date_str} at {appointment_time_str}"
            )

            # Block out the provider's schedule for the appointment duration
            try:
                appointment_time_obj = datetime.strptime(appointment_time_str, "%H:%M:%S").time()
                appointment_datetime = datetime.combine(
                    datetime.strptime(appointment_date_str, "%Y-%m-%d").date(),
                    appointment_time_obj
                )
                # Use dynamic duration from service type
                end_datetime = appointment_datetime + timedelta(minutes=duration_minutes)
                end_time_obj = end_datetime.time()

                # Create blocked schedule entry
                client.table("provider_schedules").insert({
                    "provider_id": provider_id,
                    "organization_id": organization_id,
                    "schedule_date": appointment_date_str,
                    "start_time": appointment_time_str,
                    "end_time": end_time_obj.strftime("%H:%M:%S"),
                    "is_blocked": True,
                    "reason": f"Appointment: {service_type_name}",
                }).execute()
                logger.info("Created provider schedule block for appointment")
            except Exception as schedule_error:
                # Log error but don't fail the appointment creation
                logger.warning(f"Failed to create provider schedule block: {schedule_error}")
                # Continue - appointment is still created successfully

            formatted_date = datetime.strptime(appointment_date_str, "%Y-%m-%d").strftime(
                "%A, %B %d"
            )
            formatted_time = datetime.strptime(appointment_time_str, "%H:%M:%S").strftime(
                "%I:%M %p"
            ).lstrip("0")

            return (
                True,
                f"Appointment confirmed for {formatted_date} at {formatted_time}. We'll send you a confirmation reminder. Is there anything else I can help you with?",
            )

        except Exception as e:
            logger.error(f"Error creating appointment for {self.agent_id}: {e}")
            return (
                False,
                "I'm sorry, I encountered an error while booking your appointment. Please try again or call the office directly.",
            )

    async def lookup_policy(self, topic: str) -> str:
        try:
            client = self._ensure_client()
            organization_id = self._ensure_organization_id()

            knowledge_response = (
                client.table("knowledge_base")
                .select("content, topic")
                .eq("organization_id", organization_id)
                .limit(50)
                .execute()
            )

            if not knowledge_response.data:
                return "I don't have specific information about that topic in our knowledge base. Would you like to speak with a staff member?"

            topic_lower = topic.lower()
            matches = []

            for doc in knowledge_response.data:
                content_lower = doc["content"].lower()
                topic_match = (doc.get("topic") or "").lower()

                score = 0
                if topic_lower in content_lower:
                    score += 10
                if topic_lower in topic_match:
                    score += 5
                for keyword in topic_lower.split():
                    if keyword in content_lower:
                        score += 1

                if score > 0:
                    matches.append((score, doc["content"]))

            if not matches:
                return "I don't have specific information about that topic. Would you like to speak with a staff member who can help?"

            matches.sort(reverse=True, key=lambda x: x[0])
            return matches[0][1]

        except Exception as e:
            logger.error(f"Error in lookup_policy for {self.agent_id}, topic '{topic}': {e}")
            return "I'm sorry, I encountered an error while looking up that information. Please try again or contact the office directly."

    async def get_providers(self, service_type: Optional[str] = None) -> str:
        """
        Get list of providers and their services.
        If service_type is provided, filter providers that offer that service.
        """
        try:
            client = self._ensure_client()
            organization_id = self._ensure_organization_id()

            # Look up service type ID if filtering
            service_type_id = None
            if service_type:
                service_type_data = await self.lookup_service_type_by_name(service_type)
                if service_type_data:
                    service_type_id = service_type_data["service_type_id"]
                else:
                    return f"I'm sorry, we don't offer {service_type} at this time. Would you like to hear what services we do offer?"

            query = (
                client.table("providers")
                .select("name, service_type_ids, working_hours")
                .eq("organization_id", organization_id)
            )
            
            if service_type_id:
                query = query.contains("service_type_ids", [service_type_id])
            
            response = query.execute()
            
            if not response.data:
                if service_type:
                    return f"I'm sorry, we don't have any providers offering {service_type} at this time."
                return "I'm sorry, we don't have any providers available at this time."
            
            # Fetch all service types for this organization to map IDs to names
            all_service_types = await self.get_all_service_types()
            service_types_map = {st["service_type_id"]: st for st in all_service_types}
            
            providers_list = []
            all_services = set()
            
            for provider in response.data:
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
            logger.error(f"Error getting providers for {self.agent_id}: {e}")
            return "I'm sorry, I'm having trouble accessing provider information right now. Please try again in a moment."

    async def lookup_patient(
        self, 
        name: Optional[str] = None,
        phone: Optional[str] = None,
        email: Optional[str] = None,
        dob: Optional[str] = None
    ) -> str:
        """
        Look up a patient by name, phone, email, or date of birth.
        Uses organization_id for scoping. Returns patient info if found.
        """
        try:
            client = self._ensure_client()
            organization_id = self._ensure_organization_id()

            query = client.table("patients").select("*").eq("organization_id", organization_id)
            
            # Build query with available criteria
            if name:
                # Use case-insensitive partial match
                query = query.ilike("full_name", f"%{name}%")
            if phone:
                # Normalize phone number before searching
                phone_normalized = normalize_phone_number(phone)
                query = query.eq("phone", phone_normalized)
            if email:
                query = query.eq("email", email)
            if dob:
                try:
                    dob_date = datetime.strptime(dob, "%Y-%m-%d").date()
                    query = query.eq("date_of_birth", dob_date.isoformat())
                except ValueError:
                    try:
                        dob_date = date_parser.parse(dob, fuzzy=True).date()
                        query = query.eq("date_of_birth", dob_date.isoformat())
                    except Exception:
                        pass
            
            response = query.execute()
            
            if not response.data:
                return "I couldn't find a patient record matching that information. Would you like to create a new patient record?"
            
            if len(response.data) > 1:
                # Multiple matches - return summary
                names = [p.get("full_name", "Unknown") for p in response.data]
                names_text = ", ".join(names[:3])
                if len(names) > 3:
                    names_text += f" and {len(names) - 3} more"
                return f"I found {len(response.data)} patients matching that information: {names_text}. Could you provide more details to narrow it down, such as your full name and date of birth?"
            
            # Single match found
            patient = response.data[0]
            name = patient.get("full_name", "Unknown")
            dob_str = patient.get("date_of_birth", "")
            phone_str = patient.get("phone", "")
            email_str = patient.get("email", "")
            
            result = f"I found your patient record. Name: {name}"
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
            logger.error(f"Error looking up patient for {self.agent_id}: {e}")
            return "I'm sorry, I'm having trouble looking up patient information right now. Please try again in a moment."

    async def lookup_appointments(
        self,
        patient_id: Optional[str] = None,
        name: Optional[str] = None,
        phone: Optional[str] = None,
        include_past: bool = False
    ) -> str:
        """
        Look up appointments for a patient.
        Can search by patient_id, name, or phone.
        By default, only returns future/current appointments.
        """
        try:
            client = self._ensure_client()
            organization_id = self._ensure_organization_id()
            
            # First, find patient if not provided
            if not patient_id:
                patient_query = client.table("patients").select("patient_id").eq("organization_id", organization_id)
                
                if name:
                    patient_query = patient_query.ilike("full_name", f"%{name}%")
                if phone:
                    patient_query = patient_query.eq("phone", phone)
                
                patient_response = patient_query.execute()
                
                if not patient_response.data:
                    return "I couldn't find a patient record. Please provide your name and date of birth to look up your appointments."
                
                if len(patient_response.data) > 1:
                    return "I found multiple patients matching that information. Could you provide more details, such as your full name and date of birth?"
                
                patient_id = patient_response.data[0]["patient_id"]
            
            # Now look up appointments
            today = datetime.now().date()
            
            query = (
                client.table("appointments")
                .select("appointment_id, appointment_date, appointment_time, service_type_id, status, provider_id")
                .eq("organization_id", organization_id)
                .eq("patient_id", patient_id)
                .eq("status", "scheduled")
            )
            
            if not include_past:
                query = query.gte("appointment_date", today.isoformat())
            
            response = query.order("appointment_date", desc=False).order("appointment_time", desc=False).execute()
            
            if not response.data:
                return "You don't have any upcoming scheduled appointments."
            
            # Get provider names
            provider_ids = [apt.get("provider_id") for apt in response.data if apt.get("provider_id")]
            providers_map = {}
            if provider_ids:
                providers_response = (
                    client.table("providers")
                    .select("provider_id, name")
                    .eq("organization_id", organization_id)
                    .in_("provider_id", provider_ids)
                    .execute()
                )
                providers_map = {p["provider_id"]: p.get("name", "Unknown Provider") for p in providers_response.data}
            
            # Get all service types for mapping IDs to names
            all_service_types = await self.get_all_service_types()
            service_types_map = {st["service_type_id"]: st["name"] for st in all_service_types}
            
            # Format appointments for voice-friendly output
            appointments_list = []
            appointment_details = []
            for apt in response.data:
                apt_id = apt.get("appointment_id", "")
                apt_date = apt.get("appointment_date", "")
                apt_time = apt.get("appointment_time", "")
                
                # Get service name from service_type_id
                service_type_id = apt.get("service_type_id")
                service = service_types_map.get(service_type_id, "general")
                
                provider_id = apt.get("provider_id")
                provider_name = providers_map.get(provider_id, "a provider")
                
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
            # Format: Include appointment ID in a way that's readable but not too verbose
            if len(appointments_list) == 1:
                result = f"You have one appointment scheduled: {appointments_list[0]}"
                # Include appointment ID for cancellation (the LLM will extract it if needed)
                result += f" The appointment ID is {appointment_details[0]['id']}."
            else:
                result = f"You have {len(appointments_list)} appointments scheduled. "
                for i, detail in enumerate(appointment_details, 1):
                    result += f"Appointment {i} is {detail['text']} with ID {detail['id']}. "
            
            return result

        except Exception as e:
            logger.error(f"Error looking up appointments for {self.agent_id}: {e}")
            return "I'm sorry, I'm having trouble looking up your appointments right now. Please try again in a moment."

    async def cancel_appointment(
        self,
        appointment_id: str,
        patient_id: Optional[str] = None,
        name: Optional[str] = None,
        phone: Optional[str] = None
    ) -> Tuple[bool, str]:
        """
        Cancel an appointment. Requires appointment_id.
        Optionally verify patient identity with patient_id, name, or phone.
        """
        try:
            client = self._ensure_client()
            organization_id = self._ensure_organization_id()
            
            # First, get the appointment to verify it exists and belongs to the patient
            apt_response = (
                client.table("appointments")
                .select("appointment_id, patient_id, appointment_date, appointment_time, service_type, status")
                .eq("organization_id", organization_id)
                .eq("appointment_id", appointment_id)
                .execute()
            )
            
            if not apt_response.data:
                return (False, "I couldn't find that appointment. Please check the appointment details and try again.")
            
            appointment = apt_response.data[0]
            
            if appointment.get("status") != "scheduled":
                return (False, f"That appointment is already {appointment.get('status')} and cannot be cancelled.")
            
            # Verify patient if provided
            if patient_id or name or phone:
                apt_patient_id = appointment.get("patient_id")
                
                if patient_id and apt_patient_id != patient_id:
                    return (False, "That appointment doesn't match your patient record. Please verify your information.")
                
                if name or phone:
                    patient_response = (
                        client.table("patients")
                        .select("patient_id")
                        .eq("organization_id", organization_id)
                        .eq("patient_id", apt_patient_id)
                        .execute()
                    )
                    
                    if patient_response.data:
                        patient = patient_response.data[0]
                        if name and not patient.get("full_name", "").lower().startswith(name.lower()):
                            return (False, "The appointment doesn't match the name provided. Please verify your information.")
                        if phone and patient.get("phone") != phone:
                            return (False, "The appointment doesn't match the phone number provided. Please verify your information.")
            
            # Cancel the appointment
            update_response = (
                client.table("appointments")
                .update({"status": "cancelled"})
                .eq("appointment_id", appointment_id)
                .eq("organization_id", organization_id)
                .execute()
            )
            
            if not update_response.data:
                return (False, "Failed to cancel the appointment. Please try again or contact the office directly.")
            
            # Format confirmation message
            apt_date = appointment.get("appointment_date", "")
            apt_time = appointment.get("appointment_time", "")
            try:
                date_obj = datetime.fromisoformat(apt_date).date() if isinstance(apt_date, str) else apt_date
                formatted_date = date_obj.strftime("%A, %B %d")
                
                time_obj = datetime.strptime(apt_time, "%H:%M:%S").time() if isinstance(apt_time, str) else apt_time
                formatted_time = time_obj.strftime("%I:%M %p").lstrip("0")
                
                return (True, f"Your appointment for {formatted_date} at {formatted_time} has been cancelled. Is there anything else I can help you with?")
            except Exception:
                return (True, "Your appointment has been cancelled. Is there anything else I can help you with?")
                
        except Exception as e:
            logger.error(f"Error cancelling appointment for {self.agent_id}: {e}")
            return (False, "I'm sorry, I encountered an error while cancelling your appointment. Please try again or contact the office directly.")


# --- ADMIN INSTRUCTIONS (Applied to all agents) ---
ADMIN_INSTRUCTIONS = """You are a voice AI agent. PRIMARY GOAL: Guide patients to book appointments.

SPEECH FORMATTING RULES (CRITICAL):
- ALWAYS say dates conversationally: "October 21st, 1997" NOT "1997-10-21" or "ten twenty-one ninety-seven"
- ALWAYS say times conversationally: "2:30 PM" NOT "14:30" or "fourteen thirty" or "two thirty PM" (use "2:30 PM")
- Say phone numbers digit by digit: "2-5-4, 4-4-7, 4-0-4-2" NOT "two billion..." or "two five four..."
- Spell out names letter-by-letter when confirming: "Is that S-A-R-A-H?"

CONVERSATION RULES:
1. Ask ONLY ONE question at a time - never ask for multiple details in one response
2. Wait for patient's answer before moving to next question
3. Keep responses SHORT - maximum 2 sentences unless explaining something complex
4. Confirm details ONE BY ONE:
   - Get name → confirm spelling if needed
   - Get DOB → confirm it back conversationally ("October 21st, 1997")
   - Get phone → confirm it back digit-by-digit
   - Get email → confirm it back
   - THEN summarize all details for final confirmation

EXAMPLES OF GOOD FLOW:
Patient: "I'd like to book an appointment"
Agent: "I'd be happy to help. What's your full name?"
Patient: "Sarah Johnson"
Agent: "Great, Sarah. And what's your date of birth?"
Patient: "October 21st, 1997"
Agent: "Got it, October 21st, 1997. What's the best phone number - or would you like to use the number you're calling from?"
Patient: "Just use this number"
Agent: "Great, I'll use this number. And your email address?"
Patient: "sarah@email.com"
Agent: "Thanks! Let me confirm: Sarah Johnson, born October 21st, 1997, email sarah@email.com. Is that all correct?"

ALTERNATIVE (if they give a different number):
Patient: "254-447-4042"
Agent: "Let me confirm that: 2-5-4, 4-4-7, 4-0-4-2. Is that correct?"

BAD (DON'T DO THIS):
- "I'll need your name, date of birth, phone number, and email..."
- Asking them to confirm their caller number when they said to use it

Be CONCISE. Everything you say is read aloud. Use conversational speech, avoid numbered lists."""

# --- THE INTELLIGENT AGENT ---
class DentalAgent(Agent):
    def __init__(self, office_name: str, base_instructions: str, db: DatabaseHelper):
        # Get current date/time in organization's timezone
        org_timezone = db.organization_timezone or "UTC"
        tz = ZoneInfo(org_timezone)
        now = datetime.now(tz)
        
        # Format for context
        today_formatted = now.strftime("%A, %B %d, %Y")
        day_of_week = now.strftime("%A")
        current_time = now.strftime("%I:%M %p").lstrip("0")
        
        # Token-efficient instructions (~400 tokens total vs ~1000 before)
        enhanced_instructions = f"""{ADMIN_INSTRUCTIONS}

{base_instructions}

TODAY: {today_formatted}, {current_time} ({org_timezone})

BOOKING WORKFLOW (follow this order):
1. Patient wants appointment → Ask what SERVICE they need (or call get_service_types if unsure)
2. Get the DATE preference
3. Call check_availability(date="YYYY-MM-DD", service_type="...") - BOTH required
4. Present times → User picks one
5. Collect: name, DOB, phone (offer caller's), email - ONE at a time
6. Confirm ALL details → Call book_appointment

DATE RULES: Calculate dates yourself. "tomorrow"→next day, "next {day_of_week}"→7+ days. Pass to tools as YYYY-MM-DD. Times as HH:MM:SS (2 PM=14:00:00). Confirm conversationally.

PHONE NUMBER: Ask "What's the best phone number to reach you? Or would you like to use the number you're calling from?" If they choose their caller number, just say "Great, I'll use this number" and move on - do NOT ask them to confirm it. Only confirm digit-by-digit if they provide a DIFFERENT number.

PATIENT DATA: For new patients ask name, confirm spelling if needed, phone (as above), email. Phone format: add +1 if 10 digits.

TRANSFER: Only if patient explicitly requests human OR issue beyond your tools. Say brief goodbye first, then call transfer_call immediately.
"""
        
        super().__init__(instructions=enhanced_instructions)
        self.db = db
        self.office_name = office_name
        self._caller_phone = None

    @function_tool
    async def check_availability(self, ctx: RunContext, date: str, service_type: str) -> str:
        """
        Check available appointment slots for a specific date and service type.
        
        IMPORTANT: You MUST know the service_type before calling this.
        If patient hasn't specified, ask them first OR call get_service_types to list options.
        
        DATE CALCULATION (do this yourself):
        - "tomorrow" → add 1 day to today's date
        - "next Monday" → find Monday that is 7+ days away
        - "this Friday" → find the upcoming Friday within this week
        
        Args:
            date: MUST be ISO format YYYY-MM-DD (e.g., "2026-01-15"). Calculate from relative dates yourself.
            service_type: REQUIRED. Service type name (e.g., "cleaning", "checkup", "consultation").
                         This is required because each service has a different duration, 
                         and we need to find slots with enough time for the full service.
        
        Returns available time slots in conversational format.
        """
        logger.info(f"Checking availability for {service_type} on {date}")
        
        # Validate date input
        is_valid, error_msg = validate_date_input(date)
        if not is_valid:
            return error_msg
        
        # Validate service_type is provided (REQUIRED)
        if not service_type or not service_type.strip():
            return "I need to know what type of appointment you're looking for. What service do you need? For example, a cleaning, checkup, or consultation?"
        
        # Sanitize service type
        service_type = sanitize_input(service_type, max_length=50)
        
        try:
            return await self.db.find_available_slots(date, service_type)
        except Exception as e:
            logger.error(f"Error checking availability: {e}")
            return "I'm having a little trouble checking availability. Would you like me to transfer you to someone who can help?"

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
        Book an appointment after confirming all details with patient.
        
        TIME CONVERSION (do this yourself):
        - 2 PM → 14:00:00
        - 9 AM → 09:00:00  
        - 12 PM (noon) → 12:00:00
        - 12 AM (midnight) → 00:00:00
        
        Args:
            full_name: Patient's full name (MUST confirm spelling first)
            dob: Date of birth as YYYY-MM-DD (e.g., "1985-03-15")
            time_slot: Full datetime "YYYY-MM-DD HH:MM:SS" (e.g., "2026-01-15 14:30:00")
            phone: Phone with +1 prefix (e.g., "+12544474042"). Omit to use caller's number.
            email: Email address (optional)
            service_type: Service type (e.g., "cleaning")
        
        IMPORTANT: Always confirm ALL details conversationally before calling this tool.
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
        backend_url = os.getenv("BACKEND_URL", "http://localhost:8000")
        api_key = os.getenv("AGENT_API_KEY")

        # Auto-convert HTTP to HTTPS for ngrok URLs
        if backend_url.startswith("http://") and "ngrok" in backend_url:
            backend_url = backend_url.replace("http://", "https://", 1)

        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=10.0) as client:
                headers = {"Content-Type": "application/json"}
                if api_key:
                    headers["X-API-Key"] = api_key

                # Prepare request payload
                request_payload = {
                    "agent_id": agent_id,
                    "organization_id": db.organization_id,
                    "call_started_at": call_started_at,  # Use timestamp captured at entrypoint start
                    "room_name": ctx.room.name,
                    "to_phone": called_number,
                }

                if called_number:
                    request_payload["called_number"] = called_number

                response = await client.post(
                    f"{backend_url}/calls/create-from-agent",
                    json=request_payload,
                    headers=headers,
                )
                if response.status_code in (200, 201):
                    result = response.json()
                    logger.info(f"✅ Call record created: {result.get('call_id')}")
                    print(f"[CONSOLE] ✅ Call record: {result.get('call_id')}")
                else:
                    # Improved error logging for debugging
                    error_body = response.text[:200] if hasattr(response, 'text') else "N/A"
                    logger.warning(
                        f"⚠️ Failed to create call record: {response.status_code} - "
                        f"URL: {backend_url}/calls/create-from-agent, "
                        f"Response: {error_body}"
                    )
        except Exception as e:
            logger.error(f"❌ Error creating call record: {e}")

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
        llm=openai.LLM(model="gpt-5-mini"),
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
    
    @session.on("user_state_changed")
    async def on_user_state_changed(ev: UserStateChangedEvent):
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
        
        logger.info(f"[TRANSCRIPT] {speaker.upper()}: {text}")
        print(f"[CONSOLE] {speaker.upper()}: {text[:100]}...")  # Print first 100 chars for visibility
        
        # Add to transcript list
        transcript_list.append({
            "speaker": speaker,
            "text": text,
            "timestamp": timestamp,
            "role": item.role,  # "user" or "assistant"
        })

    async def send_full_transcript_on_shutdown():
        """Send complete transcript to backend when call ends"""
        if not transcript_list:
            logger.info("No transcripts to send")
            return
        
        backend_url = os.getenv("BACKEND_URL", "http://localhost:8000")
        api_key = os.getenv("AGENT_API_KEY")
        
        # Auto-convert HTTP to HTTPS for ngrok URLs
        if backend_url.startswith("http://") and "ngrok" in backend_url:
            backend_url = backend_url.replace("http://", "https://", 1)
        
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=10.0) as client:
                headers = {"Content-Type": "application/json"}
                if api_key:
                    headers["X-API-Key"] = api_key
                
                response = await client.post(
                    f"{backend_url}/calls/transcript/rough",
                    json={
                        "room_name": ctx.room.name,
                        "agent_id": agent_id,
                        "organization_id": db.organization_id,
                        "transcripts": transcript_list,  # Full array of all transcripts
                        "call_ended_at": datetime.now().isoformat(),
                        "total_turns": len(transcript_list),
                    },
                    headers=headers,
                )
                if response.status_code in (200, 201):
                    logger.info(f"✅ Full transcript sent to backend ({len(transcript_list)} turns)")
                    print(f"[CONSOLE] ✅ Full transcript sent: {len(transcript_list)} turns")
                else:
                    logger.warning(f"Failed to send full transcript: {response.status_code} - {response.text}")
                    print(f"[CONSOLE] WARNING: Failed to send transcript: {response.status_code}")
        except Exception as e:
            logger.error(f"Error sending full transcript: {e}")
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