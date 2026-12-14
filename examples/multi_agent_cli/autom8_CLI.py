import logging
from contextlib import ExitStack
from pathlib import Path
from time import time_ns

from pyfiglet import Figlet


# IMPORTAND: Run pip install "autom8[dev]" for this to work.
from dotenv import load_dotenv
load_dotenv()


try:
    import readline  # Enables line editing (e.g., arrow keys) on compatible terminals
except ImportError:
    pass

try:
    from prompt_toolkit import prompt as terminal_input  # pt_prompt
    from prompt_toolkit.formatted_text import ANSI
except Exception:  # pragma: no cover - optional dependency
    terminal_input = None

from autom8 import Agent, ToolRequest, load_agent_config

USER_COLOR = "\u001b[94m"
ASSISTANT_COLOR = "\u001b[93m"
RESET_COLOR = "\u001b[0m"


EXECUTION_ID = time_ns() // 1_000_000

def print_tool_request(item):
    if isinstance(item, ToolRequest):
        print(f"\nCalling {item.name}: {item.arguments}")


def main() -> None:
    mcp_logger = logging.getLogger("autom8.mcp")
    mcp_handler = logging.StreamHandler()
    mcp_handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    mcp_logger.addHandler(mcp_handler)
    mcp_logger.setLevel(logging.WARNING)
    mcp_logger.propagate = False
    print(Figlet(font="big").renderText("Autom8"))

    # config_path = Path(__file__).with_name("grok_agent_config.yaml")
    config_path = Path(__file__).with_name("agent_config.yaml")
    print(f"Execution: {EXECUTION_ID}")
    executors = [Agent.from_config(load_agent_config(str(config_path), agent_id), record=True, execution_id=EXECUTION_ID)
                 for agent_id in ("coder", "reviewer")]
    synthesizer = Agent.from_config(load_agent_config(str(config_path), "synthesizer"), record=True, execution_id=EXECUTION_ID)
    with ExitStack() as connections:
        for agent in [*executors, synthesizer]:
            connections.enter_context(agent.connect())
            server_statuses = list(agent.mcp_status.values())
            print(f"{agent.agent_id} · Ready · {len(agent.tool_registry)} Python tools · "
                  f"{server_statuses.count('connected')} MCP connected · {server_statuses.count('unavailable')} unavailable")
        while True:
            try:
                if terminal_input is not None:
                    user_input = terminal_input(ANSI(f"\n{USER_COLOR}>{RESET_COLOR} "), mouse_support=True)
                else:
                    user_input = input(f"\n{USER_COLOR}>{RESET_COLOR} ")
            except (KeyboardInterrupt, EOFError):
                break

            executor_answers = []
            for executor in executors:
                print(f"\n{executor.agent_id} is investigating…")
                result = executor.invoke(user_input, on_item=print_tool_request)
                executor_answers.append(f"{executor.agent_id}:\n{result.response}")
            synthesis_prompt = f"Original question:\n{user_input}\n\nIndependent executor answers:\n" + "\n\n".join(executor_answers)
            result = synthesizer.invoke(synthesis_prompt)

            print(f"\n{ASSISTANT_COLOR}{result.response}{RESET_COLOR}")


if __name__ == "__main__":
    main()
