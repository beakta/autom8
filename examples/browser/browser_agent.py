from pathlib import Path

from dotenv import load_dotenv

from autom8 import Agent, Message, Reasoning, ToolRequest, load_agent_config
from autom8.tools import browser_close_tool

REASONING_COLOR = "\u001b[34m"
RESET_COLOR = "\u001b[0m"


def print_item(item) -> None:
    if isinstance(item, Reasoning):
        print(f"\n{REASONING_COLOR}Thinking: {item.text}{RESET_COLOR}")
    elif isinstance(item, Message):
        print(f"\nAssistant: {item.text}")
    elif isinstance(item, ToolRequest):
        print(f"\nCalling {item.name}: {item.arguments}")


def main() -> None:
    load_dotenv()
    config_path = Path(__file__).with_name("agent_config.yaml")
    agent = Agent.from_config(load_agent_config(str(config_path)), record=False)
    print("Browser assistant. Type quit to exit.")
    try:
        while True:
            try:
                message = input("\nYou: ").strip()
            except (KeyboardInterrupt, EOFError):
                print()
                break
            if message.lower() in ("quit", "exit"):
                break
            if not message:
                continue
            agent.invoke(message, on_item=print_item)
    finally:
        browser_close_tool()


if __name__ == "__main__":
    main()
