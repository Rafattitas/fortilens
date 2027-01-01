FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONUTF8=1
WORKDIR /app
COPY management/requirements.txt /app/management/requirements.txt
RUN python -m pip install --no-cache-dir --disable-pip-version-check -r management/requirements.txt
COPY management /app/management
COPY portable /app/portable
USER 10001:10001
EXPOSE 3030
ENTRYPOINT ["python", "-m", "management.app"]
