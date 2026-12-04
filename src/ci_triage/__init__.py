"""CI/CD failure triage agent.

Reads a failed GitHub Actions run, finds the root cause, proposes a patch,
verifies it in an ephemeral sandbox and reports the result on the pull request.
"""

__version__ = "0.1.0"

__all__ = ["__version__"]
