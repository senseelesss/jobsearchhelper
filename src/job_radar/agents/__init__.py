"""Agent crew that runs after the deterministic daily cycle.

Each agent is a bounded, independently testable stage with its own budget:

- writer: tailored cover letters for shortlisted vacancies, delivered once to Telegram.
- inbox: deterministic classification of employer replies in Gmail; updates the
  application ledger (applied/interview/rejected) and alerts on interviews.
- coach: weekly funnel report with optional AI search suggestions.

Agents never submit applications and never contact employers.
"""
