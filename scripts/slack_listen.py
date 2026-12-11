#!/usr/bin/env python3
"""Listen in Slack for an item request and post one proposal to approve."""

from __future__ import annotations

from procurement_agent.slack.listener import run_listener

if __name__ == "__main__":
    run_listener()
