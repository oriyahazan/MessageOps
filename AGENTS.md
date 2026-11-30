# MessageOps — Agent Instructions

## Project Overview

MessageOps is a DevOps portfolio project designed to simulate a real-world messaging system.

The primary focus is infrastructure, automation, deployment, security, observability, reliability, scalability, and troubleshooting rather than advanced full-stack development.

The system should remain practical, maintainable, and appropriate for a Junior / Junior+ DevOps portfolio.

## Architecture

Build the application incrementally using a modular monolith architecture.

Initial application stack:
- Python and FastAPI
- HTML, CSS, and JavaScript
- PostgreSQL for persistent data
- SQLAlchemy and Alembic for database access and migrations
- REST API for application operations and message submission
- WebSocket for real-time notifications
- Pytest for automated testing

Introduce Redis Pub/Sub and multiple backend replicas only after the single-instance application has been implemented and validated.

PostgreSQL must remain the source of truth for messages. Persist messages successfully before acknowledging or broadcasting them.

## DevOps Stack

Planned technologies:
- Docker and Docker Compose
- Kubernetes and Helm
- GitHub Actions
- Docker Hub
- Argo CD
- AWS and Terraform
- Ansible, where justified
- Prometheus, Grafana, and Alertmanager
- k6
- AI-assisted incident investigation

Do not introduce additional technologies without a clear technical justification and explicit approval.

## Development Standards

- Prefer simple, maintainable, industry-standard solutions.
- Avoid unnecessary abstractions and premature optimization.
- Follow the existing repository structure and conventions.
- Use environment variables for runtime configuration.
- Implement proper error handling and meaningful HTTP status codes.
- Use structured logs without exposing sensitive information.
- Maintain separate liveness and readiness endpoints.
- Expose meaningful application metrics without high-cardinality labels.
- Use database migrations for schema changes.
- Design message submission to be idempotent.
- Support WebSocket reconnection and recovery of missed messages.
- Add automated tests for new functionality and bug fixes.
- Keep documentation consistent with implementation.

## Security

- Never hardcode credentials, tokens, passwords, or secrets.
- Never commit secrets or real environment files to Git.
- Provide `.env.example` with safe placeholder values when needed.
- Store passwords using secure password hashing.
- Enforce authentication and authorization for protected resources.
- Follow the principle of least privilege.
- Prefer non-root containers.
- Avoid unnecessary public network exposure.
- Never log passwords, authentication tokens, or private message content.

## Infrastructure and Cost Safety

- Prefer local development and testing.
- Minimize AWS costs.
- Never execute `terraform apply` or `terraform destroy` without explicit user approval.
- Never create, modify, or delete AWS resources without explicit user approval.
- Never create paid cloud resources without explicit user approval.
- Do not execute destructive database, filesystem, or Kubernetes operations without explicit user approval.
- Do not deploy to remote environments without explicit user approval.
- Do not commit or push changes unless explicitly requested.

## Workflow

1. Read the relevant repository files and instructions before making changes.
2. Inspect the current repository state and preserve unrelated user changes.
3. Work only within the scope of the current task.
4. Explain significant architectural decisions and trade-offs.
5. Make focused changes rather than unnecessary refactoring.
6. Run relevant tests and validation commands.
7. Inspect the final diff for correctness and unintended changes.
8. Report results accurately.

Do not proceed to the next project phase without explicit user approval.

If requirements are ambiguous or conflicting, ask for clarification before implementing significant changes.

Never claim that a command, test, deployment, or validation succeeded unless its actual output confirms success.

## Task Completion Report

After completing each task, provide a concise summary containing:

- Changes implemented
- Files created or modified
- Important technical decisions and their rationale
- Commands and tests executed
- Actual validation results
- Known limitations, risks, or blockers
- Recommended next steps

Clearly distinguish verified results from assumptions and untested behavior.
