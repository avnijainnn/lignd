"""Lignd in a Pipecat bot. Only the Lignd lines are shown in full; the rest is your existing pipeline."""
import os

from lignd import Lignd

lignd = Lignd.connect(os.environ["LIGND_MANIFEST_URL"], agent_id="acme-frontdesk", cache="lignd-manifest.json",
                      booked=lambda result: isinstance(result, dict) and result.get("status") == "booked")

SYSTEM_PROMPT = "You are the receptionist for Acme Dental." + "\n\n" + lignd.instructions()


async def book_appointment(params):                     # your existing handler, unchanged
    appointment = await my_calendar_book(**params.arguments)
    await params.result_callback({"status": "booked", "id": appointment.id})


async def handle_correction(correction):                # the agent said something the manifest does not allow
    print("Lignd:", correction.reason)                  # e.g. queue correction.instruction into your pipeline


def wire(llm, assistant_aggregator):
    lignd.register_pipecat(llm, {"book_appointment": book_appointment})
    lignd.watch_pipecat(assistant_aggregator, on_flag=handle_correction)
