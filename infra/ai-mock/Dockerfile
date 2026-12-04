# The AI mock (issue #1408): the test stacks' stand-in for an AI provider. Standard
# library only, so the image is the services' Python base (tag and digest, pinned
# equal by tests/unit/test_uv_pins.py) and one file; no package is installed.
# docker-compose.ai-mock.yml builds it and runs it read-only with every capability
# dropped; nothing outside the test stacks starts it.
FROM python:3.12.16-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

WORKDIR /app

COPY ai_mock.py /app/ai_mock.py

RUN useradd --no-create-home --shell /bin/false appuser
USER appuser

EXPOSE 8000

CMD ["python", "-I", "-B", "/app/ai_mock.py"]
