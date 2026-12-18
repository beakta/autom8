import logging
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

from autom8 import Agent, Message, ToolRequest, load_agent_config


def print_item(item) -> None:
    if isinstance(item, Message):
        print(f"\nAssistant: {item.text}")
    elif isinstance(item, ToolRequest):
        print(f"\nCalling {item.name}: {item.arguments}")


def main() -> None:
    load_dotenv()
    logging.basicConfig(format="%(levelname)s: %(message)s")  # Shows why the calendar is unavailable.
    config = load_agent_config(str(Path(__file__).with_name("agent_config.yaml")))
    # The calendar tools need dates, so tell the model when "today" is.
    config["system_prompt"] += f" Now is {datetime.now().astimezone().isoformat(timespec='minutes')}."
    agent = Agent.from_config(config, record=True)
    with agent.connect():
        if agent.mcp_status["calendar"] != "connected":
            print("Google Calendar is unavailable; see the warning above.")
            return
        print("Calendar assistant. Type quit to exit.")
        while True:
            try:
                message = input("\nYou: ").strip()
            except (KeyboardInterrupt, EOFError):
                print()
                break
            if message.lower() in ("quit", "exit"):
                break
            if message:
                agent.invoke(message, on_item=print_item)


if __name__ == "__main__":
    main()
