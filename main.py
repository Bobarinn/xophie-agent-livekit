# import os
# import logging
# import json
# from dataclasses import dataclass, field
# from typing import Optional

# from dotenv import load_dotenv
# from supabase import create_client, Client

# from livekit import api
# from livekit.agents import (
#     Agent,
#     AgentSession,
#     JobContext,
#     JobProcess,
#     RoomInputOptions,
#     RoomOutputOptions,
#     RunContext,
#     WorkerOptions,
#     cli,
#     metrics,
# )
# from livekit.plugins.turn_detector.multilingual import MultilingualModel
# from livekit.agents.job import get_job_context
# from livekit.agents.llm import function_tool
# from livekit.agents.voice import MetricsCollectedEvent
# from livekit.plugins import silero, deepgram, noise_cancellation

# logger = logging.getLogger("faq-agent")

# load_dotenv(dotenv_path=".env.local")

# # Lazy initialization of Supabase client
# _supabase_client: Optional[Client] = None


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


# @dataclass
# class FAQ:
#     """Represents a single FAQ entry"""
#     question: str
#     answer: str


# @dataclass
# class FAQData:
#     """Shared data for the FAQ agent"""
#     agent_id: Optional[str] = None
#     faqs: list[FAQ] = field(default_factory=list)

# async def fetch_agent_details(agent_id: str):
#     """
#     Fetch the name, instructions and other details for a given agent from Supabase.
#     """
#     try:
#         supabase = get_supabase_client()
#         agent_instructions = supabase.table("agent").select("instructions").eq("agent_id", agent_id).execute()
#         agent_name = supabase.table("agent").select("name").eq("agent_id", agent_id).execute()
#         agent_greeting = supabase.table("agent").select("greeting").eq("agent_id", agent_id).execute()
#         return agent_name.data[0]["name"], agent_instructions.data[0]["instructions"], agent_greeting.data[0]["greeting"]
#     except Exception as e:
#         logger.error(f"Error fetching agent instructions from Supabase: {e}")
#         return "", "", ""
    
    
# async def fetch_faqs_from_supabase(agent_id: str) -> list[FAQ]:
#     """
#     Fetch all FAQs for a given agent from Supabase.
    
#     Steps:
#     1. Get all FAQ groups tied to this agent
#     2. Get all FAQs from those groups
#     3. Return them as FAQ objects
#     """
#     try:
#         supabase = get_supabase_client()
#         # Step 1: Get FAQ group IDs for this agent
#         agent_faq_groups = supabase.table("agent_faq_groups").select(
#             "faq_group_id"
#         ).eq("agent_id", agent_id).execute()

#         faq_group_ids = [item["faq_group_id"] for item in agent_faq_groups.data]

#         if not faq_group_ids:
#             logger.info(f"No FAQ groups found for agent {agent_id}")
#             return []

#         # Step 2: Get all FAQs from these groups
#         faqs_data = supabase.table("faqs").select(
#             "question, answer"
#         ).in_("faq_group_id", faq_group_ids).execute()

#         # Step 3: Convert to FAQ objects
#         faqs = [FAQ(question=item["question"], answer=item["answer"]) 
#                 for item in faqs_data.data]

#         logger.info(f"Fetched {len(faqs)} FAQs for agent {agent_id}")
#         return faqs

#     except Exception as e:
#         logger.error(f"Error fetching FAQs from Supabase: {e}")
#         return []


# def format_faqs_for_agent(faqs: list[FAQ]) -> str:
#     """
#     Format FAQs into a string that the agent can use in its instructions.
#     This will be injected into the agent's context.
#     """
#     if not faqs:
#         return "No FAQs available."

#     formatted = "Here are the FAQs you can reference:\n\n"
#     for i, faq in enumerate(faqs, 1):
#         formatted += f"{i}. Q: {faq.question}\n   A: {faq.answer}\n\n"

#     return formatted


# class VoiceAssistantAgent(Agent):
#     """Main FAQ support agent that answers customer questions"""

#     def __init__(self, faqs: list[FAQ], agent_name: str, agent_instructions: str, agent_greeting: str) -> None:
#         # Format FAQs for the agent to use
#         faq_context = format_faqs_for_agent(faqs)

#         instructions = (
#             "You are a helpful voice assistant support agent. Your job is to answer questions of visitors to the website questions "
#             "\n\n"
#             "IMPORTANT GUIDELINES:\n"
#             "1. Use the data to answer questions accurately\n"
#             "2. If a question is not covered, politely let the visitor know and offer to connect them with a human agent (find the human agents name from the details provided\n"
#             "3. Be friendly, concise, and professional\n"
#             "4. If the customer seems frustrated or needs urgent help, offer to transfer them to a human agent\n"
#             "\n\n"
#             f"{faq_context}"
#             f"Other details: {agent_name}, {agent_instructions}, {agent_greeting}"
#         )

#         super().__init__(instructions=instructions)
#         self.faqs = faqs

#     async def on_enter(self):
#         """Generate an initial greeting when the agent enters the session"""
#         self.session.generate_reply()

#     @function_tool
#     async def transfer_to_human(
#         self,
#         context: RunContext[FAQData],
#         reason: str,
#     ):
#         """
#         Transfer the conversation to a human agent.
#         This can be called if the customer needs help beyond FAQ scope.
        
#         Args:
#             reason: Why the transfer is needed
#         """
#         logger.info(f"Transfer requested. Reason: {reason}")
        
#         # In a real app, you'd queue this for a human agent
#         await self.session.generate_reply(
#             instructions="Acknowledge that you're connecting the customer to a human agent. "
#             "Thank them for their patience.",
#             allow_interruptions=False
#         )
        
#         # End the session
#         job_ctx = get_job_context()
#         await job_ctx.api.room.delete_room(api.DeleteRoomRequest(room=job_ctx.room.name))


# def prewarm(proc: JobProcess):
#     """Prewarm function to load models before sessions start"""
#     proc.userdata["vad"] = silero.VAD.load()


# async def entrypoint(ctx: JobContext):
#     """Main entrypoint for the agent"""
#     await ctx.connect()

#     # Extract agent_id from room metadata
    
#     try:
#         room_metadata = json.loads(ctx.room.metadata) if ctx.room.metadata else {}
#         logger.info("Room metadata received: %s", room_metadata)
#         agent_id = room_metadata.get("agent_id")
#     except (json.JSONDecodeError, AttributeError) as exc:
#         logger.error("Failed to parse room metadata: %s", exc)
#         agent_id = None

#     if not agent_id:
#         logger.error("No agent_id found in room metadata")
#         return

#     logger.info(f"Starting FAQ agent with agent_id: {agent_id}")

#     # Fetch FAQs from Supabase
#     faqs = await fetch_faqs_from_supabase(agent_id)
#     logger.info(
#         "FAQ lookup complete for agent_id %s: %s",
#         agent_id,
#         "found entries" if faqs else "no FAQs found",
#     )

#     # Fetch agent details from Supabase
#     agent_name, agent_instructions, agent_greeting = await fetch_agent_details(agent_id)

#     # Create the FAQ agent
#     agent = VoiceAssistantAgent(faqs, agent_name, agent_instructions, agent_greeting)

#     # Create the session with AssemblyAI STT, GPT-4.1-mini LLM, Cartesia TTS, and turn detection
#     session = AgentSession[FAQData](
#         stt=deepgram.STT(model="nova-3"),
#         llm="openai/gpt-4.1-mini",
#         tts="cartesia/sonic-3:1463a4e1-56a1-4b41-b257-728d56e93605",
#         vad=ctx.proc.userdata["vad"],
#         turn_detection=MultilingualModel(),
#         userdata=FAQData(agent_id=agent_id, faqs=faqs),
#     )

#     # Collect metrics
#     usage_collector = metrics.UsageCollector()

#     @session.on("metrics_collected")
#     def _on_metrics_collected(ev: MetricsCollectedEvent):
#         metrics.log_metrics(ev.metrics)
#         usage_collector.collect(ev.metrics)

#     async def log_usage():
#         summary = usage_collector.get_summary()
#         logger.info(f"Usage: {summary}")

#     ctx.add_shutdown_callback(log_usage)

#     # Start the session
#     await session.start(
#         agent=agent,
#         room=ctx.room,
#         room_input_options=RoomInputOptions(
#             noise_cancellation=noise_cancellation.BVC(),
#         ),
#         room_output_options=RoomOutputOptions(transcription_enabled=True),
#     )


# if __name__ == "__main__":
#     cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint, prewarm_fnc=prewarm))