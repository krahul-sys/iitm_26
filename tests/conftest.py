import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rca_agent.agent import Agent                     # noqa: E402
from rca_agent.simulator import generate              # noqa: E402


@pytest.fixture
def platform(tmp_path):
    """Make a broken platform. Returns (folder, truth)."""
    def make(scenario, seed=1, name="platform", **options):
        folder = str(tmp_path / name)
        return folder, generate(folder, scenario, seed, **options)
    return make


@pytest.fixture
def investigate():
    """Run the agent and close it again. Returns (package, agent)."""
    def run(source, **options):
        agent = Agent(source, **options)
        try:
            return agent.run(), agent
        finally:
            agent.close()
    return run


@pytest.fixture(scope="session")
def solved(tmp_path_factory):
    """One finished investigation, shared by the tests that only read it."""
    folder = str(tmp_path_factory.mktemp("solved"))
    truth = generate(folder, "credential_rotated", 5, layout="classic", hostile=True, decoys=True)
    agent = Agent(folder)
    package = agent.run()
    agent.close()
    return package, agent, truth, folder
