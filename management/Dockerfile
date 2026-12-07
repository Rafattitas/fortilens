FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONUTF8=1
WORKDIR /app
COPY management/requirements.txt /app/management/requirements.txt
RUN python -m pip install --no-cache-dir --disable-pip-version-check -r management/requirements.txt
COPY management /app/management
COPY portable /app/portable
USER 10001:10001
EXPOSE 3030
ENTRYPOINT ["python", "-m", "management.app"]
