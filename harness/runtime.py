"""Public lifecycle API and explicit composition for the execution kernel."""
from __future__ import annotations

from .run_context import RunContext
from .services import Services


class Runtime:
    def __init__(self, config, repo, state=None, backend=None, commander="astra", operation=None):
        self.context = RunContext(config, repo, state, backend, commander, operation)
        self.services = Services(self.context)

    @property
    def run(self):
        return self.context.run

    @run.setter
    def run(self, value):
        self.context.run = value

    @property
    def config(self):
        return self.context.config

    @property
    def repo(self):
        return self.context.repo

    @property
    def state(self):
        return self.context.state

    @property
    def directory(self):
        return self.context.directory

    @property
    def worktree(self):
        return self.context.worktree

    @property
    def memory(self):
        return self.context.memory

    @property
    def backend(self):
        return self.context.backend

    @backend.setter
    def backend(self, value):
        self.context.backend = value

    @property
    def commander(self):
        return self.context.commander

    @property
    def operation(self):
        return self.context.operation

    def start(self, goal, plan=None, *, scope=(), pause_after_plan=False, step=False):
        return self.services.lifecycle.start(goal, plan, scope=scope, pause_after_plan=pause_after_plan, step=step)

    def load_run(self, ident):
        return self.services.lifecycle.load_run(ident)

    def abandon(self, ident, *, confirm_exited=()):
        return self.services.lifecycle.abandon(ident, confirm_exited=confirm_exited)

    def constrain(self, ident, value):
        return self.services.lifecycle.constrain(ident, value)

    def waive(self, ident, value):
        return self.services.lifecycle.waive(ident, value)

    def withdraw_waiver(self, ident, waiver_id):
        return self.services.lifecycle.withdraw_waiver(ident, waiver_id)

    def resume(self, ident, *, step=False, approve_plan=None, reverify=False, confirm_exited=(),
               scope=(), environment_update=None, operator_decision=None,
               reject_request=None, accept_review=None, no_dispatch=False, limit=()):
        return self.services.lifecycle.resume(ident, step=step, approve_plan=approve_plan, reverify=reverify,
            confirm_exited=confirm_exited,
            scope=scope, environment_update=environment_update, operator_decision=operator_decision,
            reject_request=reject_request, accept_review=accept_review, no_dispatch=no_dispatch, limit=limit)

    def execute(self, supplied_plan=None, *, step=False):
        return self.services.scheduler.execute(supplied_plan, step=step)
