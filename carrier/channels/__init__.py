"""Channels: pluggable adapters translating to/from Signals
(ledger: ``carrier.channels``, ``carrier.ask_user``).

A channel has two directions:
- inbound:  external message -> Signal (posted to the bus)
- outbound: Signal/question/notification -> rendered for the user

The question/answer flow: the agent raises ``ask_user`` -> the runner routes
the question to the run's originating channel -> the channel renders it
natively -> the user's answer is posted back as a Signal that resumes the run.
"""
