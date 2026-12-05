"""Lignd in a LiveKit agent. Only the Lignd lines are shown in full; the rest is your existing agent."""
from livekit.agents import Agent, RunContext, function_tool

from lignd import Lignd

lignd = Lignd.from_file("acme.lignd.json", mode="enforce", booked=lambda result: result == "booked")


class FrontDesk(Agent):
    def __init__(self):
        super().__init__(instructions="You are the receptionist for Acme Dental.\n\n" + lignd.instructions())

    @function_tool
    @lignd.tool
    async def book_appointment(self, context: RunContext, start_time: str, service: str = "cleaning") -> str:
        """Book an appointment. start_time is ISO 8601 with a timezone offset."""
        await my_calendar_book(start_time, service)
        return "booked"


async def entrypoint(session):
    lignd.watch_livekit(session)        # in enforce mode, asks the model to correct a wrong price or promise
