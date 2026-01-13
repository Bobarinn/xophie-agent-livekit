# import logging
# import json
# import os
# import re
# import asyncio
# from typing import Optional, Dict, Tuple
# from datetime import datetime, timedelta, timezone
# from zoneinfo import ZoneInfo
# from functools import wraps

# from dateutil import parser as date_parser
# from dateutil.relativedelta import relativedelta
# from dotenv import load_dotenv
# from supabase import create_client, Client
# from openai import OpenAI
# import httpx

# from livekit import api
# from livekit.protocol.sip import TransferSIPParticipantRequest
# from livekit.agents import (
#     Agent,
#     AgentServer,
#     AgentSession,
#     BackgroundAudioPlayer,
#     AudioConfig,
#     BuiltinAudioClip,
#     JobContext,
#     JobProcess,
#     RunContext,
#     WorkerOptions,
#     cli,
#     metrics,
# )
# from livekit.agents.job import get_job_context
# from livekit.agents.llm import function_tool
# from livekit.agents.voice import room_io, MetricsCollectedEvent
# from livekit.agents.voice.events import ConversationItemAddedEvent
# from livekit.plugins import openai, deepgram, cartesia, silero, noise_cancellation
# from livekit.plugins.turn_detector.multilingual import MultilingualModel

# # --- CONSTANTS ---
# APPOINTMENT_DURATION_MINUTES = 30  # Standard appointment duration
# EMBEDDING_MODEL = "text-embedding-3-small"  # OpenAI embedding model
# EMBEDDING_DIMENSIONS = 1536  # Dimensions for text-embedding-3-small

# # Retry configuration
# MAX_RETRIES = 3
# INITIAL_RETRY_DELAY = 0.1  # 100ms
# MAX_RETRY_DELAY = 2.0  # 2 seconds

# # --- CONFIGURATION ---
# load_dotenv(dotenv_path=".env.local")

# # ✅ Ensure logs actually show up (stdout handler)
# logging.basicConfig(
#     level=logging.INFO,
#     format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
# )

# logger = logging.getLogger("dental-agent")
# logger.setLevel(logging.INFO)

# # --- LAZY INITIALIZATION ---
# _supabase_client: Optional[Client] = None
# _openai_client: Optional[OpenAI] = None


# def get_supabase_client() -> Client:
#     """Get or create the Supabase client (lazy initialization)"""
#     global _supabase_client
#     if _supabase_client is None:
#         SUPABASE_URL = os.getenv("SUPABASE_URL")
#         SUPABASE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY")
#         if not SUPABASE_URL or not SUPABASE_KEY:
#             raise ValueError(
#                 "SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must be set in environment variables"
#             )
#         _supabase_client = create_client(SUPABASE_URL, SUPABASE_KEY)
#     return _supabase_client


# def get_openai_client() -> OpenAI:
#     """Get or create the OpenAI client (lazy initialization)"""
#     global _openai_client
#     if _openai_client is None:
#         api_key = os.getenv("OPENAI_API_KEY")
#         if not api_key:
#             raise ValueError("OPENAI_API_KEY must be set in environment variables")
#         _openai_client = OpenAI(api_key=api_key)
#     return _openai_client



# async def check_availability(self, ctx: RunContext, date: str, service_type: str) -> str:
#         logger.info(f"Checking availability for {service_type} on {date}")
#         try:
#             timezone = self.db.organization_timezone or "UTC"
#             iso_date = parse_date_string(date, timezone=timezone)
#             return await self.db.find_available_slots(iso_date, service_type)
#         except ValueError as e:
#             logger.warning(f"Date parsing error: {e}")
#             return str(e)
#         except Exception as e:
#             logger.error(f"Error checking availability: {e}")
#             return "I'm sorry, I'm having trouble checking availability right now. Please try again in a moment."
        

# def parse_date_string(date_str: str, timezone: Optional[str] = None) -> str:
#     """
#     Parse natural language date strings to ISO format (YYYY-MM-DD).
#     """
#     date_str = date_str.strip()

#     tz = ZoneInfo(timezone) if timezone else ZoneInfo("UTC")
#     today = datetime.now(tz).date()

#     date_str_lower = date_str.lower()

#     if date_str_lower == "today":
#         return today.isoformat()
#     elif date_str_lower == "tomorrow":
#         return (today + timedelta(days=1)).isoformat()
#     elif date_str_lower.startswith("next "):
#         date_str = date_str_lower.replace("next ", "").strip()
#         if "week" in date_str:
#             base_date = today + timedelta(days=7)
#             date_str = date_str.replace("week ", "").strip()
#         else:
#             base_date = today + timedelta(days=7)

#         try:
#             parsed_date = date_parser.parse(date_str, default=base_date)
#             if parsed_date.date() < base_date:
#                 parsed_date = parsed_date + relativedelta(weeks=1)
#             return parsed_date.date().isoformat()
#         except Exception:
#             pass

#     try:
#         default_dt = datetime.now(tz) if timezone else datetime.now()
#         parsed_date = date_parser.parse(date_str, fuzzy=True, default=default_dt)
#         return parsed_date.date().isoformat()
#     except Exception as e:
#         logger.error(f"Failed to parse date string '{date_str}': {e}")
#         raise ValueError(
#             f"Could not understand the date '{date_str}'. Please specify a date like 'January 15th' or 'next Tuesday'."
#         )


# def parse_time_slot(time_slot_str: str, timezone: Optional[str] = None) -> Tuple[str, str]:
#     """
#     Parse time slot string to extract date and time.
    
#     The time_slot_str should contain both date and time information.
#     Examples:
#     - "January 6, 2026 12:30 PM"
#     - "next Tuesday at 2:00 PM"
#     - "tomorrow at 10:00 AM"
#     - "2026-01-06 12:30 PM"
#     """
#     if not time_slot_str or not time_slot_str.strip():
#         raise ValueError("Time slot string cannot be empty. Must include both date and time.")
    
#     time_slot_str = time_slot_str.strip()
    
#     # Pattern to match time (e.g., "12:30 PM", "2:00 AM", "14:30")
#     time_pattern = r"(\d{1,2}):(\d{2})\s*(AM|PM)?"
#     time_match = re.search(time_pattern, time_slot_str, re.IGNORECASE)

#     time_str = None
#     if time_match:
#         hour = int(time_match.group(1))
#         minute = int(time_match.group(2))
#         am_pm = time_match.group(3)

#         if am_pm:
#             am_pm = am_pm.upper()
#             if am_pm == "PM" and hour != 12:
#                 hour += 12
#             elif am_pm == "AM" and hour == 12:
#                 hour = 0

#         time_str = f"{hour:02d}:{minute:02d}:00"
#         # Remove the time pattern from the string to get the date part
#         date_part = re.sub(time_pattern, "", time_slot_str, flags=re.IGNORECASE).strip()
#         # Clean up common separators like "at", "on"
#         date_part = re.sub(r"\s+(at|on)\s+", " ", date_part, flags=re.IGNORECASE).strip()
#     else:
#         date_part = time_slot_str

#     # If date_part is empty after removing time, raise error
#     if not date_part:
#         raise ValueError(
#             f"Could not extract date from '{time_slot_str}'. "
#             "The time slot must include both date and time (e.g., 'January 6, 2026 12:30 PM')."
#         )

#     # Parse the date part (handles relative dates like "tomorrow", "next Tuesday")
#     try:
#         date_str = parse_date_string(date_part, timezone=timezone)
#     except ValueError as e:
#         raise ValueError(
#             f"Could not understand the date in '{time_slot_str}'. "
#             f"Error: {str(e)}. "
#             "Please provide the full date and time together (e.g., 'January 6, 2026 12:30 PM')."
#         )

#     if not time_str:
#         raise ValueError(
#             f"Could not extract time from '{time_slot_str}'. "
#             "Please include a time like '10:00 AM' along with the date."
#         )

#     return (date_str, time_str)


# parse_date_string("next Sunday", timezone="America/Chicago")

# parse_date_string("tomorrow", timezone="America/New_York")


# parse_time_slot("January 12, 2026 at 10:00 AM", timezone="America/New_York")

