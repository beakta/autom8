from pathlib import Path

from dotenv import load_dotenv

from autom8 import Agent, load_agent_config
from autom8.tools import browser_close_tool


def main() -> None:
    load_dotenv()
    config_path = Path(__file__).with_name("agent_config.yaml")
    agent = Agent.from_config(load_agent_config(str(config_path)), record=True)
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
            result = agent.invoke(message)
            print(f"\nAssistant: {result.response}")
    finally:
        browser_close_tool()


if __name__ == "__main__":
    main()
