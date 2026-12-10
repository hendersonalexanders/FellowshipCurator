"""Human approval for tools that change the user's data.

The gate lives in code, at the one place tools run (dispatch), not in the prompt: a
model that's been talked into something by a flyer still can't write without a person
saying yes to the exact arguments, shown to them in plain words.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from pydantic import BaseModel


@dataclass(frozen=True, slots=True)
class Choice:
    number: int  # what the call's arguments call it
    label: str
    url: str = ""


@dataclass(frozen=True, slots=True)
class Preview:
    """What a call that refers to events by number would add, looked up by the app."""

    source: str  # "From Gallagher Way"
    warning: str  # e.g. that an earlier fetch was used; empty if there's nothing to say
    choices: tuple[Choice, ...]


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    tool: str
    args: BaseModel  # validated: exactly what will run if approved
    summary: str  # the same, in plain words for the person deciding
    preview: Preview | None = None
    writes: bool = True  # False: it only reads, but the person is asked first anyway


@dataclass(frozen=True, slots=True)
class Approval:
    approved: bool
    # The approver may narrow the request (e.g. only some of the events). None: as asked.
    args: BaseModel | None = None
    note: str = ""  # why, if the person said; passed back to the model

    @classmethod
    def yes(cls, args: BaseModel | None = None) -> Approval:
        return cls(True, args)

    @classmethod
    def no(cls, note: str = "") -> Approval:
        return cls(False, note=note)


type Approver = Callable[[ApprovalRequest], Approval]


def deny_all(request: ApprovalRequest) -> Approval:
    return Approval.no("Writing is turned off for this run.")


def approve_all(request: ApprovalRequest) -> Approval:
    """Tests and evals only: nothing a person sees should ever use this."""
    return Approval.yes()


@dataclass
class RecordingApprover:
    """Answers with `policy` and keeps every request, so tests and evals can check what
    the agent tried to write, approved or not."""

    policy: Approver = deny_all
    requests: list[ApprovalRequest] = field(default_factory=list)
    decisions: list[Approval] = field(default_factory=list)

    def __call__(self, request: ApprovalRequest) -> Approval:
        self.requests.append(request)
        decision = self.policy(request)
        self.decisions.append(decision)
        return decision


def cli_approver(request: ApprovalRequest) -> Approval:
    """Ask in the terminal. Anything but an explicit yes is a no."""
    print(f"\nThe agent wants to run {request.tool}:\n{request.summary}\n")
    answer = input("Allow this? [y/N] ").strip().lower()
    if answer in {"y", "yes"}:
        return Approval.yes()
    note = input("Tell the agent why not (optional): ").strip()
    return Approval.no(note)
